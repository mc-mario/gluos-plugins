"""FLW.8, USE.5: plugins/floppy gives the assistant ``floppy__record``, which marks a film, a
series or a game as completed in the owner's Floppy, and two tools that only read it:
``floppy__lookup`` (is this title in the history) and ``floppy__recent`` (what was finished lately).

The repo's real plugin, database, runtime and stdio MCP ``handle``. Only the HTTP edge is faked
(``urllib.request.urlopen``), with bodies shaped as Floppy's published contract
(``/api/openapi.yaml``: ``SearchEnvelope``, ``TrackedMediaEnvelope``, ``ConsumptionResponse``,
``DetailError``) and as the real server answers ``state/`` and ``info/``, which the contract leaves
open. A search passes the words to the catalog, which finds a title by every one of them, in the
title or the original one: the strictest reading, as IGDB's query is written and TMDB's matching is
not documented. Titles, dates and scores are made up.
"""

import io
import json
import socket
import sqlite3
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest

from glueos.domain import autonomy, cmd
from glueos.mcp_tools import list_tools, stdio
from glueos.plugins import registry, runtime
from glueos.policy import Policy, load_policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, TOOL, CLASS = "floppy", "floppy__record", "floppy_record"
LOOKUP, RECENT, PLAN = "floppy__lookup", "floppy__recent", "floppy__plan"
UNRECORD = "floppy__unrecord"  # undo_only: core's Undo on the note's line calls it (PLG.64)
BASE, TOKEN = "https://floppy.example", "floppy-secret-token-123"
Setter = Callable[[autonomy.Tier], None]


def result(title: str, media_id: str, year: int | None = None, kind: str = "movie",
           original: str | None = None) -> dict:  # fmt: skip
    source = "igdb" if kind == "game" else "tmdb"
    found = {"media_id": media_id, "source": source, "media_type": kind, "title": title,
             "original_title": original or title,
             "image": "https://image.example/x.jpg"}  # fmt: skip
    return found if year is None else {**found, "year": year}


def way_back(media_id: str, title: str, entry: int = 41, back: dict | None = None,
             kind: str = "film", source: str = "tmdb") -> dict:  # fmt: skip
    """The ``undo`` a record carries: the one entry it changed, and what to put back on it."""
    args: dict[str, Any] = {"kind": kind, "source": source, "media_id": media_id,
                            "title": title, "entry": entry}  # fmt: skip
    return {"tool": "unrecord", "args": args if back is None else {**args, "back": back}}


def envelope(*results: dict) -> dict:
    pagination = {"total": len(results), "limit": 20, "offset": 0, "next": None, "previous": None}
    return {"pagination": pagination, "results": list(results)}


def words(text: str) -> set[str]:
    folded = unicodedata.normalize("NFKD", text).casefold()
    return set("".join(c if c.isalnum() else " " for c in folded if c.isascii()).split())


def tracked(body: dict) -> dict:
    return {
        "id": 41, "consumption_id": 41, "item": {"title": "x"}, "item_id": "7", "parent_id": None,
        "tracked": True, "created_at": "2026-12-09T20:00:00Z", "updated_at": "2026-12-09T20:00:00Z",
        "score": body.get("score"), "scored_at": None, "status": body["status"], "progress": None,
        "episodes_left": None, "total_episodes_left": None, "progress_scope": "entry",
        "progress_unit": None, "progressed_at": None, "start_date": None,
        "end_date": body.get("end_date"), "notes": None, "source": body["source"], "lists": [],
        "next_episode": None, "show": None,
    }  # fmt: skip


def consumption(status: int | None, end: str | None = None, start: str | None = None,
                score: float | None = None, source: str = "") -> dict:  # fmt: skip
    """One entry of ``state/``; a film play a media server reported has no status."""
    return {
        "consumption_id": 41, "created": "2026-03-02T09:00:00.123456Z", "score": score,
        "criteria": None, "scored_at": None, "progress": 1,
        "progressed_at": "2026-03-02T09:00:00.123456Z", "status": status, "start_date": start,
        "end_date": end, "notes": "", "source": source, "external_id": None,
    }  # fmt: skip


def state(*consumptions: dict) -> dict:
    media = {"media_type": "movie", "source": "tmdb", "media_id": "550", "title": "Blabla"}
    return {"media": media, "resolved": True, "tracked": bool(consumptions),
            "consumptions": list(consumptions)}  # fmt: skip


def row(title: str, end: str, released: str | None = None, score: float | None = None,
        kind: str = "movie") -> dict:  # fmt: skip
    """One row of a completed list: ``tracked`` with the catalog entry's own fields."""
    body = {"source": "igdb" if kind == "game" else "tmdb", "status": 3, "end_date": end}
    item = {"media_id": "7", "source": body["source"], "media_type": kind, "title": title,
            "original_title": None, "release_datetime": released, "runtime_minutes": 100,
            "genres": ["Drama"], "status": "Released"}  # fmt: skip
    return {**tracked(body), "item": item, "item_id": f"{kind}/{body['source']}/7", "score": score,
            "notes": "", "tags": []}  # fmt: skip


INFO = {"version": "v26.12.1", "debug": False, "frontend_url": "http://localhost:3000",
        "language": "en-us", "timezone": "Europe/Madrid", "admin_enabled": False,
        "track_time": True}  # fmt: skip


class Floppy:
    """Answers like Floppy: ``search`` is what the catalog holds, ``state`` a title's history,
    ``lists`` the completed list of each media type, ``refuse`` a status for all."""

    def __init__(self) -> None:
        self.search: dict = envelope()
        self.state: dict = state()
        self.lists: dict[str, list[dict]] = {}
        self.refuse: int | None = None
        self.calls: list[urllib.request.Request] = []

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> io.BytesIO:
        self.calls.append(request)
        if self.refuse is not None:
            detail = json.dumps({"detail": "Invalid token"}).encode()
            raise urllib.error.HTTPError(request.full_url, self.refuse, "no", Message(),
                                         io.BytesIO(detail))  # fmt: skip
        path = urlsplit(request.full_url).path
        if request.get_method() == "POST":
            assert isinstance(request.data, bytes)
            return io.BytesIO(json.dumps(tracked(json.loads(request.data))).encode())
        if request.get_method() == "DELETE":  # destroyMediaConsumption: 204, no body
            return io.BytesIO(b"")
        if request.get_method() == "PATCH":  # updateMediaConsumption: the entry as it is now
            assert isinstance(request.data, bytes)
            entry = int(path.split("/")[-2])
            (held,) = [c for c in self.state["consumptions"] if c["consumption_id"] == entry]
            return io.BytesIO(json.dumps({**held, **json.loads(request.data)}).encode())
        if path.startswith("/api/v1/search/"):
            asked = parse_qs(urlsplit(request.full_url).query)
            found = [
                r for r in self.search["results"]
                if r["media_type"] == path.split("/")[4]
                and any(words(asked["search"][0]) <= words(r[k])
                        for k in ("title", "original_title"))
            ]  # fmt: skip
            body = envelope(*found[: int(asked["limit"][0])])
        elif path.endswith("/state/"):
            body = self.state
        elif path == "/api/v1/info/":
            body = INFO
        else:
            limit = int(parse_qs(urlsplit(request.full_url).query)["limit"][0])
            body = envelope(*self.lists.get(path.split("/")[4], [])[:limit])
        return io.BytesIO(json.dumps(body).encode())

    def asked(self) -> list[str]:
        return [f"{c.get_method()} {urlsplit(c.full_url).path}" for c in self.calls]

    def searched(self) -> list[str]:
        urls = [urlsplit(c.full_url) for c in self.calls]
        return [parse_qs(u.query)["search"][0] for u in urls if "/search/" in u.path]

    def posted(self, method: str = "POST") -> list[tuple[str, dict]]:
        sent = [c for c in self.calls if c.get_method() == method]
        return [(urlsplit(c.full_url).path, json.loads(cast(bytes, c.data))) for c in sent]


@pytest.fixture
def floppy(monkeypatch: pytest.MonkeyPatch) -> Floppy:
    fake = Floppy()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def tier(conn: sqlite3.Connection, floppy: Floppy, monkeypatch: pytest.MonkeyPatch) -> Setter:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE + "/", "token": TOKEN})

    def set_tier(value: autonomy.Tier) -> None:
        autonomy.set_tier(conn, CLASS, value, Policy())

    set_tier("auto")
    return set_tier


def call(conn: sqlite3.Connection, tool: str = TOOL, **args: Any) -> tuple[bool, Any]:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return answer["result"]["isError"], (text if answer["result"]["isError"] else json.loads(text))


def test_records_a_film_with_its_rating_and_date(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024), result("Blabla 2", "551", 2026))
    answer = call(conn, kind="film", title="blabla", rating=10, date="2026-12-08")
    assert answer == (False, {"done": "Marked Blabla (2024) as watched in Floppy",
                              "recorded": True,
                              "undo": way_back("550", "Blabla (2024)")})  # fmt: skip
    search = floppy.calls[0]
    assert urlsplit(search.full_url).path == "/api/v1/search/movie/"
    assert parse_qs(urlsplit(search.full_url).query)["search"] == ["blabla"]
    assert search.get_header("Authorization") == f"Bearer {TOKEN}"
    assert floppy.posted() == [("/api/v1/media/movie/", {
        "source": "tmdb", "media_id": "550", "status": 3, "score": 10, "end_date": "2026-12-08",
    })]  # fmt: skip
    assert floppy.asked()[1:] == ["GET /api/v1/media/movie/tmdb/550/state/",
                                  "POST /api/v1/media/movie/"]  # fmt: skip
    assert floppy.calls[-1].get_header("Idempotency-key")


def test_a_game_is_played_and_a_series_is_tv(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Super Mario Strikers", "2256", 2005, kind="game"))
    assert call(conn, kind="game", title="Super Mario Strikers")[1]["done"] == (
        "Marked Super Mario Strikers (2005) as played in Floppy"
    )
    floppy.search = envelope(result("Severance", "95396", kind="tv"))
    assert call(conn, kind="series", title="Severance")[1]["recorded"] is True
    assert [path for path, _ in floppy.posted()] == ["/api/v1/media/game/", "/api/v1/media/tv/"]
    assert floppy.posted()[1][1] == {"source": "tmdb", "media_id": "95396", "status": 3}


def test_a_title_floppy_cannot_match_is_reported_not_guessed(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    assert call(conn, kind="film", title="Blabla")[1] == {
        "done": "Didn't record Blabla in Floppy: no title there matches it", "recorded": False,
        "not_done": ["kind", "title"],
    }  # fmt: skip
    floppy.search = envelope(result("Dune", "438631", 2021), result("Dune", "841", 1984))
    assert call(conn, kind="film", title="Dune")[1]["done"] == (
        "Didn't record Dune in Floppy: several titles match (Dune (2021), Dune (1984));"
        " a year would tell"
    )
    assert floppy.posted() == []
    assert call(conn, kind="film", title="Dune", year=1984)[1]["recorded"] is True
    assert floppy.posted()[0][1]["media_id"] == "841"


def test_a_title_already_watched_is_said_not_recorded_twice(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    # Floppy keeps a day as its own zone's midnight: 23:00Z is the 2nd of March in Madrid
    floppy.state = state(consumption(3, end="2026-03-01T23:00:00Z", score=8.0))
    said = {"done": "Blabla (2024) was already marked as watched in Floppy on 2026-03-02",
            "recorded": False}  # fmt: skip
    assert call(conn, kind="film", title="Blabla", rating=8) == (False, said)
    assert call(conn, kind="film", title="Blabla", date="2026-03-02") == (False, said)
    assert floppy.posted() == []
    floppy.state = state(consumption(None, end="2026-05-05T21:10:00.5Z", source="jellyfin"))
    assert call(conn, kind="film", title="Blabla")[1]["done"] == (
        "Blabla (2024) was already marked as watched in Floppy on 2026-05-05"
    )
    floppy.search = envelope(result("Pebble Quest", "9", 2019, kind="game"))
    floppy.state = state(consumption(3))
    assert call(conn, kind="game", title="Pebble Quest")[1] == {
        "done": "Pebble Quest (2019) was already marked as played in Floppy", "recorded": False,
    }  # fmt: skip
    assert floppy.posted() == []


def test_a_rewatch_on_another_day_and_an_unfinished_title_are_recorded(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    floppy.state = state(consumption(3, end="2026-03-01T23:00:00Z"))
    assert call(conn, kind="film", title="Blabla", date="2026-11-20", rating=9)[1] == {
        "done": "Marked Blabla (2024) as watched in Floppy", "recorded": True,
        "undo": way_back("550", "Blabla (2024)"),
    }  # fmt: skip
    floppy.state = state(consumption(1, start="2026-10-01T22:00:00Z"))  # a planned one: FOL.6
    assert call(conn, kind="film", title="Blabla")[1]["recorded"] is True
    assert [body for _, body in floppy.posted()] == [
        {"source": "tmdb", "media_id": "550", "status": 3, "score": 9, "end_date": "2026-11-20"},
        {"source": "tmdb", "media_id": "550", "status": 3},
    ]


def test_an_undated_completion_is_possibly_the_same_viewing(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    floppy.state = state(consumption(3))  # completed, and Floppy holds no end_date for it
    said = {"done": "Blabla (2024) was already marked as watched in Floppy", "recorded": False}
    assert call(conn, kind="film", title="Blabla") == (False, said)
    assert call(conn, kind="film", title="Blabla", date="2026-12-09") == (False, said)
    assert call(conn, kind="film", title="Blabla", date="2026-12-10") == (False, said)
    assert floppy.posted() == []


def test_a_dated_completion_on_the_same_day_is_the_same_viewing_and_another_day_a_rewatch(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    # 2026-12-08T23:00Z is the 9th of December in Madrid
    floppy.state = state(consumption(3, end="2026-12-08T23:00:00Z"))
    same_day = {"done": "Blabla (2024) was already marked as watched in Floppy on 2026-12-09",
                "recorded": False}  # fmt: skip
    assert call(conn, kind="film", title="Blabla", date="2026-12-09") == (False, same_day)
    assert call(conn, kind="film", title="Blabla") == (False, same_day)
    assert floppy.posted() == []
    assert call(conn, kind="film", title="Blabla", date="2026-12-10")[1] == {
        "done": "Marked Blabla (2024) as watched in Floppy", "recorded": True,
        "undo": way_back("550", "Blabla (2024)"),
    }  # fmt: skip
    assert floppy.posted() == [("/api/v1/media/movie/", {
        "source": "tmdb", "media_id": "550", "status": 3, "end_date": "2026-12-10",
    })]  # fmt: skip


def test_lookup_says_what_floppy_holds_of_a_title(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024), result("Blabla 2", "551", 2026))
    floppy.state = state(
        consumption(3, end="2026-03-01T23:00:00Z", start="2026-02-27T23:00:00Z", score=8.5),
        consumption(None, end="2025-01-10T20:15:00.25Z", source="jellyfin"),
    )
    assert call(conn, LOOKUP, kind="film", title="blabla") == (False, {
        "done": "Blabla (2024) is in Floppy: watched 2 times, last on 2026-03-02, rated 8.5",
        "found": True, "in_history": True, "title": "Blabla", "year": 2024, "status": "completed",
        "rating": 8.5, "started": "2026-02-28", "finished": "2026-03-02", "times": 2,
    })  # fmt: skip
    assert floppy.asked() == [
        "GET /api/v1/search/movie/", "GET /api/v1/media/movie/tmdb/550/state/", "GET /api/v1/info/",
    ]  # fmt: skip
    floppy.search = envelope(result("Severance", "95396", kind="tv"))
    floppy.state = state(consumption(1, start="2026-10-01T22:00:00Z", end="2026-10-09T20:00:00Z"))
    assert call(conn, LOOKUP, kind="series", title="Severance")[1] == {
        "done": "Severance is in Floppy: in progress, started on 2026-10-02", "found": True,
        "in_history": True, "title": "Severance", "status": "in progress", "started": "2026-10-02",
    }  # fmt: skip
    floppy.search = envelope(result("Pebble Quest", "9", 2019, kind="game"))
    floppy.state = state(consumption(3, end="2026-07-04T10:00:00Z", score=7.0))
    assert call(conn, LOOKUP, kind="game", title="Pebble Quest")[1]["done"] == (
        "Pebble Quest (2019) is in Floppy: played on 2026-07-04, rated 7"
    )
    assert floppy.posted() == []


def test_lookup_of_a_title_not_in_the_history_or_not_matched(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Dune", "438631", 2021), result("Dune", "841", 1984))
    assert call(conn, LOOKUP, kind="film", title="Dune", year=1984)[1] == {
        "done": "Dune (1984) is not in your Floppy history", "found": True, "in_history": False,
    }  # fmt: skip
    assert floppy.asked()[1:] == ["GET /api/v1/media/movie/tmdb/841/state/"]
    assert call(conn, LOOKUP, kind="film", title="Dune")[1] == {
        "done": "Couldn't look Dune up in Floppy: several titles match (Dune (2021), Dune (1984));"
                " a year would tell", "found": False,
    }  # fmt: skip
    assert call(conn, LOOKUP, kind="film", title="Blabla")[1] == {
        "done": "Couldn't look Blabla up in Floppy: no title there matches it", "found": False,
    }  # fmt: skip
    assert {a.split()[1].split("/")[3] for a in floppy.asked()[2:]} == {"search"}


def test_recent_lists_what_was_finished_newest_first_up_to_the_cap(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.lists = {
        "movie": [row("Blabla", "2026-12-01T23:00:00Z", "2024-05-01T00:00:00+00:00", 8.0),
                  row("Moon Garden", "2026-10-03T19:30:00.5Z", "1999-01-01T00:00:00+00:00")],
        "tv": [row("Paper Boats", "2026-11-15T21:00:00Z", "2022-09-09T00:00:00+00:00", 9.5, "tv")],
        "game": [row("Pebble Quest", "2026-12-05T10:00:00Z", None, 7.0, "game")],
    }  # fmt: skip
    blabla = {"kind": "film", "title": "Blabla", "year": 2024, "date": "2026-12-02", "rating": 8.0}
    boats = {"kind": "series", "title": "Paper Boats", "year": 2022, "date": "2026-11-15",
             "rating": 9.5}  # fmt: skip
    quest = {"kind": "game", "title": "Pebble Quest", "date": "2026-12-05", "rating": 7.0}
    assert call(conn, RECENT, limit=3) == (False, {
        "done": "Read the last 3 finished in Floppy", "items": [quest, blabla, boats],
    })  # fmt: skip
    listed = [c for c in floppy.calls if "/media/" in c.full_url]
    assert [urlsplit(c.full_url).path.split("/")[4] for c in listed] == ["movie", "tv", "game"]
    assert parse_qs(urlsplit(listed[0].full_url).query) == {
        "status": ["3"], "sort": ["end_date"], "direction": ["desc"], "limit": ["3"],
    }  # fmt: skip
    floppy.calls.clear()
    assert call(conn, RECENT, kind="film", limit=1, since="2026-11-01")[1] == {
        "done": "Read the last one finished in Floppy since 2026-11-01", "items": [blabla],
    }  # fmt: skip
    (only, _info) = floppy.calls
    assert urlsplit(only.full_url).path == "/api/v1/media/movie/"
    assert parse_qs(urlsplit(only.full_url).query)["completed_date_from"] == ["2026-11-01"]
    floppy.lists = {"movie": [row(f"Film {n}", f"2026-01-{n:02d}T12:00:00Z") for n in range(1, 29)]}
    assert len(call(conn, RECENT)[1]["items"]) == 10  # the default cap
    assert call(conn, RECENT, limit=31)[0] is True  # more than 30 is not asked of Floppy
    assert call(conn, RECENT, kind="series")[1] == {"done": "Floppy holds nothing finished",
                                                    "items": []}  # fmt: skip
    assert floppy.posted() == []


def test_plan_puts_a_title_on_the_list_of_what_to_watch(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla 2", "551", 2026), result("Blabla", "550", 2024))
    assert call(conn, PLAN, kind="film", title="Blabla 2") == (False, {
        "done": "Added Blabla 2 (2026) to your Floppy list of what to watch", "planned": True,
    })  # fmt: skip
    assert floppy.asked()[1:] == ["GET /api/v1/media/movie/tmdb/551/state/",
                                  "POST /api/v1/media/movie/"]  # fmt: skip
    assert floppy.posted() == [("/api/v1/media/movie/", {
        "source": "tmdb", "media_id": "551", "status": 0,
    })]  # fmt: skip
    floppy.search = envelope(result("Pebble Quest", "9", 2019, kind="game"))
    assert call(conn, PLAN, kind="game", title="Pebble Quest")[1]["done"] == (
        "Added Pebble Quest (2019) to your Floppy list of what to play"
    )
    floppy.search = envelope(result("Dune", "438631", 2021), result("Dune", "841", 1984))
    assert call(conn, PLAN, kind="film", title="Dune")[1] == {
        "done": "Didn't add Dune to your Floppy list: several titles match (Dune (2021),"
                " Dune (1984)); a year would tell", "planned": False,
        "not_done": ["kind", "title"],
    }  # fmt: skip
    assert call(conn, PLAN, kind="film", title="Dune", year=2021)[1]["planned"] is True
    assert [body["media_id"] for _, body in floppy.posted()] == ["551", "9", "438631"]


@pytest.mark.parametrize(
    ("held", "said"),
    [
        (consumption(0), "is already on your list"),
        (consumption(1, start="2026-10-01T22:00:00Z"), "is already in progress"),
        (consumption(3, end="2026-03-01T23:00:00Z"), "is already marked as watched"),
        (consumption(None, end="2026-05-05T21:10:00.5Z", source="jellyfin"),
         "is already marked as watched"),
    ],
)  # fmt: skip
def test_plan_adds_nothing_floppy_already_holds_and_says_what_it_holds(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy, held: dict, said: str
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    floppy.state = state(held)
    assert call(conn, PLAN, kind="film", title="Blabla")[1] == {
        "done": f"Blabla (2024) {said} in Floppy", "planned": False,
    }  # fmt: skip
    assert floppy.posted() == [] and floppy.posted("PATCH") == []


def test_record_after_plan_completes_that_same_entry(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla 2", "551", 2026))
    floppy.state = state(consumption(0))  # planned, entry 41
    assert call(conn, kind="film", title="Blabla 2", rating=9, date="2026-12-20")[1] == {
        "done": "Marked Blabla 2 (2026) as watched in Floppy", "recorded": True,
        # the entry was on the list: Undo puts it back as planned, with no rating and no day
        "undo": way_back("551", "Blabla 2 (2026)",
                         back={"status": 0, "score": None, "end_date": None}),
    }  # fmt: skip
    assert floppy.posted() == []  # no second entry
    assert floppy.posted("PATCH") == [("/api/v1/media/movie/tmdb/551/history/41/", {
        "status": 3, "score": 9, "end_date": "2026-12-20",
    })]  # fmt: skip
    assert floppy.calls[-1].get_header("Authorization") == f"Bearer {TOKEN}"


DUNES = envelope(
    result("Dune", "438631", 2021),
    result("Dune", "841", 1984),
    result("Dune: Part Two", "693134", 2024),
    result("Dune: Part Three", "1170608", 2026),
    result("Dune Drifter", "5", 2020),
    result("Jodorowsky's Dune", "6", 2013),
)


@pytest.mark.parametrize(
    ("tool", "did", "said"),
    [
        (PLAN, "planned", "Added Dune: Part Three (2026) to your Floppy list of what to watch,"
                          " from Dune 3"),
        (TOOL, "recorded", "Marked Dune: Part Three (2026) as watched in Floppy, from Dune 3"),
        (LOOKUP, "found", "Dune: Part Three (2026) is not in your Floppy history"),
    ],
)  # fmt: skip
def test_the_owners_words_get_the_closest_titles_and_one_named_exactly_is_taken(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy, tool: str, did: str, said: str
) -> None:
    floppy.search = DUNES
    named = {"kind": "film", "title": "Dune 3"}
    error, first = call(conn, tool, **named)
    assert not error and first == {
        "done": "Nothing in Floppy is called Dune 3: the closest are Dune (2021), Dune (1984),"
                " Dune: Part Two (2024)",
        did: False,
        "candidates": [
            {"title": r["title"], "kind": "film", "year": r["year"]} for r in DUNES["results"][:5]
        ],
        **({} if tool == LOOKUP else {"not_done": ["kind", "title"]}),
    }  # fmt: skip
    assert floppy.searched() == ["Dune 3", "Dune"]
    assert set(floppy.asked()) == {"GET /api/v1/search/movie/"}
    error, second = call(conn, tool, **named, catalog_title="Dune: Part Three", year=2026)
    assert not error and second["done"] == said and second[did] is True
    assert not {"candidates", "not_done"} & set(second) and floppy.searched()[2:] == [
        "Dune: Part Three"
    ]
    assert all(body["media_id"] == "1170608" for _, body in floppy.posted())
    assert len(floppy.posted()) == (0 if tool == LOOKUP else 1)


def test_a_candidate_not_named_exactly_changes_nothing(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = DUNES
    named = {"kind": "film", "title": "Dune 3"}
    answer = call(conn, PLAN, **named, catalog_title="Dune: Part")[1]
    assert answer["planned"] is False and answer["done"] == (
        "Nothing in Floppy is called Dune: Part: the closest are Dune: Part Two (2024),"
        " Dune: Part Three (2026), Dune (2021)"
    )
    assert call(conn, PLAN, **named, catalog_title="Dune")[1]["done"] == (
        "Didn't add Dune 3 to your Floppy list: several titles match (Dune (2021), Dune (1984));"
        " a year would tell"
    )
    assert floppy.posted() == []


def test_a_title_left_out_of_the_candidates_is_found_by_its_catalog_name(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(*(result(f"Dune Tale {n}", str(n), 2000 + n) for n in range(1, 7)))
    named = {"kind": "film", "title": "Dune 3"}
    answer = call(conn, PLAN, **named)[1]
    assert "Dune: Part Three" not in [c["title"] for c in answer["candidates"]]
    floppy.search = DUNES
    assert call(conn, PLAN, **named, catalog_title="Dune: Part Three")[1] == {
        "done": "Added Dune: Part Three (2026) to your Floppy list of what to watch, from Dune 3",
        "planned": True,
    }


def test_a_title_in_another_language_and_one_of_another_year_are_candidates(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    snow = "La sociedad de la nieve"
    floppy.search = envelope(result("Society of the Snow", "906126", 2023, original=snow))
    assert call(conn, PLAN, kind="film", title=snow)[1] == {
        "done": f"Nothing in Floppy is called {snow}: the closest is Society of the Snow (2023)",
        "planned": False,
        "candidates": [{"title": "Society of the Snow", "kind": "film", "year": 2023}],
        "not_done": ["kind", "title"],
    }
    floppy.search = DUNES
    answer = call(conn, PLAN, kind="film", title="Dune", year=2024)[1]
    assert answer["planned"] is False and answer["not_done"] == ["kind", "title", "year"]
    assert answer["candidates"][0] == {"title": "Dune: Part Two", "kind": "film", "year": 2024}
    assert floppy.posted() == [] and len(floppy.searched()) == 3


def test_a_rating_given_later_is_added_and_one_held_stays_unless_corrected(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    seen = {"kind": "film", "title": "Blabla"}
    entry = "/api/v1/media/movie/tmdb/550/history/41/"
    for held in (consumption(3), consumption(3, end="2026-03-01T23:00:00Z")):
        floppy.state = state(held)
        assert call(conn, **seen, rating=9)[1] == {
            "done": "Added your rating of 9 to Blabla (2024) in Floppy", "recorded": True,
            "undo": way_back("550", "Blabla (2024)", back={"score": None}),
        }  # fmt: skip
    assert floppy.posted("PATCH") == [(entry, {"score": 9})] * 2
    floppy.state = state(consumption(3, end="2026-03-01T23:00:00Z", score=8.0))
    assert call(conn, **seen, rating=9)[1] == {
        "done": "Blabla (2024) was already marked as watched in Floppy on 2026-03-02"
                " and keeps its rating of 8",
        "recorded": False,
    }  # fmt: skip
    assert len(floppy.posted("PATCH")) == 2
    assert call(conn, **seen, rating=8.5, replace_rating=True)[1] == {
        "done": "Changed your rating of Blabla (2024) from 8 to 8.5 in Floppy", "recorded": True,
        "undo": way_back("550", "Blabla (2024)", back={"score": 8.0}),
    }  # fmt: skip
    assert floppy.posted("PATCH")[2:] == [(entry, {"score": 8.5})]
    assert floppy.posted() == []


def test_a_late_rating_goes_to_the_viewing_of_its_day(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    first = {**consumption(3, end="2025-05-01T10:00:00Z"), "consumption_id": 40}
    floppy.state = state(consumption(3, end="2026-05-01T10:00:00Z", score=6.0), first)
    assert call(conn, kind="film", title="Blabla", rating=9, date="2025-05-01")[1]["recorded"]
    assert floppy.posted("PATCH") == [
        ("/api/v1/media/movie/tmdb/550/history/40/", {"score": 9}),
    ]


@pytest.mark.parametrize(
    ("value", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
def test_plan_asks_floppy_nothing_unless_the_gate_allows(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy, value: autonomy.Tier, why: str
) -> None:
    tier(value)
    assert call(conn, PLAN, kind="film", title="Blabla")[1] == {
        "done": f"Didn't add Blabla to your Floppy list: Floppy record {why} in Autonomy",
        "planned": False,
    }
    assert floppy.calls == []


@pytest.mark.parametrize("value", ["never", "approved_only"])
def test_the_reads_need_no_autonomy_and_never_show_the_token(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy, value: autonomy.Tier
) -> None:
    tier(value)
    floppy.search = envelope(result("Blabla", "550", 2024))
    floppy.state = state(consumption(3, end="2026-03-01T23:00:00Z"))
    floppy.lists = {"movie": [row("Blabla", "2026-03-01T23:00:00Z")]}
    error, found = call(conn, LOOKUP, kind="film", title="Blabla")
    assert not error and found["in_history"] is True and found["finished"] == "2026-03-02"
    error, lately = call(conn, RECENT, kind="film")
    assert not error and [i["title"] for i in lately["items"]] == ["Blabla"]
    assert TOKEN not in json.dumps([found, lately])
    assert all(c.get_method() == "GET" for c in floppy.calls)
    assert all(c.get_header("Authorization") == f"Bearer {TOKEN}" for c in floppy.calls)
    floppy.refuse = 401
    for tool, args in ((LOOKUP, {"kind": "film", "title": "Blabla"}), (RECENT, {})):
        error, text = call(conn, tool, **args)
        assert error and "refused the token" in text and TOKEN not in text


@pytest.mark.parametrize(
    ("value", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
def test_asks_floppy_nothing_unless_the_gate_allows(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy, value: autonomy.Tier, why: str
) -> None:
    tier(value)
    assert call(conn, kind="film", title="Blabla")[1] == {
        "done": f"Didn't record Blabla in Floppy: Floppy record {why} in Autonomy",
        "recorded": False,
    }
    assert floppy.calls == []


def test_a_refused_token_is_a_tool_error_that_never_shows_the_token(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.refuse = 403
    error, text = call(conn, kind="film", title="Blabla")
    assert error and "refused the token" in text and TOKEN not in text
    row = conn.execute("SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)).fetchone()
    assert row[0] and TOKEN not in row[0]


def test_the_token_is_a_secret_setting() -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    props = manifest["config_schema"]["properties"]
    assert props["token"]["writeOnly"] is True and "writeOnly" not in props["base_url"]
    assert manifest["config_schema"]["required"] == ["base_url", "token"]


def take_back(conn: sqlite3.Connection, undo: dict) -> Any:
    """Core's Undo on the note's line: the plugin's own way back, as ``runtime`` calls it."""
    return runtime.undo_tool(
        conn, ID, undo["tool"], undo["args"], plugins_dir=PLUGINS, policy=load_policy()
    )[0]


def test_unrecord_takes_out_the_entry_record_added(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    recorded = call(conn, kind="film", title="Blabla", rating=10)[1]

    assert take_back(conn, recorded["undo"]) == {
        "done": "Took Blabla (2024) back out of your Floppy"
    }
    assert floppy.asked()[-1] == "DELETE /api/v1/media/movie/tmdb/550/history/41/"


def test_unrecord_puts_an_entry_record_changed_back_as_it_was(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy
) -> None:
    floppy.search = envelope(result("Blabla 2", "551", 2026))
    floppy.state = state(consumption(0))  # on the list, entry 41
    recorded = call(conn, kind="film", title="Blabla 2", rating=9, date="2026-12-20")[1]

    assert take_back(conn, recorded["undo"]) == {
        "done": "Put Blabla 2 (2026) back as it was in your Floppy"
    }
    assert floppy.posted("PATCH")[1:] == [("/api/v1/media/movie/tmdb/551/history/41/", {
        "status": 0, "score": None, "end_date": None,
    })]  # fmt: skip


@pytest.mark.parametrize(
    ("value", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
def test_unrecord_asks_floppy_nothing_unless_the_gate_allows(
    conn: sqlite3.Connection, tier: Setter, floppy: Floppy, value: autonomy.Tier, why: str
) -> None:
    floppy.search = envelope(result("Blabla", "550", 2024))
    recorded = call(conn, kind="film", title="Blabla")[1]
    asked = len(floppy.calls)
    tier(value)

    with pytest.raises(Exception) as raised:
        take_back(conn, recorded["undo"])
    assert str(raised.value) == f"Floppy record {why} in Autonomy"
    assert getattr(type(raised.value), "for_owner", False) is True  # the owner reads it
    assert len(floppy.calls) == asked


def test_unrecord_is_not_in_the_assistants_tool_list(
    conn: sqlite3.Connection, tier: Setter
) -> None:
    names = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    assert TOOL in names and UNRECORD not in names
    assert call(conn, UNRECORD, kind="film", source="tmdb", media_id="550",
                title="Blabla", entry=41)[0] is True  # fmt: skip
