"""FST.10: plugins/trakt gives the assistant four tools on the owner's Trakt and the way back from
one, offers its titles in the ``@`` menu, and keeps a title's card live in a note.

The repo's real plugin, database, app, runtime and stdio MCP ``handle``. Only the HTTP edge is
faked: ``urllib.request.urlopen`` for Trakt's API and pictures, ``httpx.HTTPTransport`` for its
token endpoint, with the bodies and codes of its published contract
(https://developer.trakt.tv/openapi.json, read 2026-12-24). Nothing here was tried against the real
Trakt. Titles, ids and dates are made up.
"""
# ruff: noqa: F811 (the harness fixture is the argument of the test that uses it)

import copy
import io
import json
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from glueos import blobs
from glueos.domain import autonomy, cmd, plugin_blocks, surfaces
from glueos.mcp_tools import list_tools, stdio
from glueos.plugins import oauth, registry
from glueos.policy import Policy
from tests.test_capture_run import FakeHarness, harness, ingest  # noqa: F401
from tests.test_plugins import MakeClient

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, CLASS, CLIENT, TOKEN = "trakt", "trakt_record", "client-id-of-the-app", "access-token-1"
OBJECTS, MENTIONS = "/api/v1/objects", "/api/v1/plugins/mentions"
WEBP = b"RIFF\x04\x00\x00\x00WEBPVP8 drawn"
NOW = datetime.now(UTC).replace(microsecond=0)
TODAY = NOW.date().isoformat()
DUNE = {"kind": "film", "id": 3, "slug": "dune-part-three-2026", "title": "Dune: Part Three",
        "year": 2026}  # fmt: skip


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def item(trakt_id: int, title: str, year: int | None) -> dict[str, Any]:
    slug = re.sub("[^a-z0-9]+", "-", f"{title} {year or ''}".lower()).strip("-")
    return {"title": title, "year": year, "ids": {"trakt": trakt_id, "slug": slug}}


class FakeTrakt:
    """Answers like Trakt: the catalog, the owner's plays, ratings and watchlist, and what it does
    to a write. ``refuse`` is a queue of ``(status, headers)`` answered before anything else."""

    def __init__(self) -> None:
        self.catalog = {
            "movie": [item(3, "Dune: Part Three", 2026), item(1, "Dune", 2021)],
            "show": [item(7, "Paper Boats", 2022)],
        }
        self.episodes = {7: [(1, 1), (1, 2), (2, 1)]}  # aired
        self.plays: list[dict[str, Any]] = []
        self.rated: dict[str, dict[int, int]] = {"movie": {}, "show": {}}
        self.listed: dict[str, dict[int, str]] = {"movie": {}, "show": {}}
        self.refuse: list[tuple[int, dict[str, str]]] = []
        self.calls: list[urllib.request.Request] = []
        self.token, self.next_id, self.page_size, self.silent = TOKEN, 9000, 250, False
        self.picture: bytes | None = WEBP

    def play(self, kind: str, trakt_id: int, at: datetime, episode: tuple[int, int] = (1, 1)):
        self.next_id += 1
        self.plays.append({"id": self.next_id, "watched_at": stamp(at), "action": "watch",
                           "kind": kind, "trakt": trakt_id, "ep": episode})  # fmt: skip

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> io.BytesIO:
        self.calls.append(request)
        url = urlsplit(request.full_url)
        assert request.get_header("User-agent") == "Gluos"
        if url.hostname != "api.trakt.tv":
            assert url.hostname == "pictures.trakt.tv" and not request.has_header("Authorization")
            assert not request.has_header("Trakt-api-key")
            if self.picture is None:
                raise self.error(404, {})
            return self.reply(self.picture)
        assert request.get_header("Trakt-api-key") == CLIENT
        assert request.get_header("Trakt-api-version") == "2"
        assert request.get_header("Content-type") == "application/json"
        if self.refuse:
            raise self.error(*self.refuse.pop(0))
        public = url.path.startswith("/genres/")
        if not public and request.get_header("Authorization") != f"Bearer {self.token}":
            raise self.error(401, {})
        if request.get_method() == "POST":
            return self.reply(json.dumps(self.write(url.path, self.body(request))).encode())
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        answer = self.read(url.path, query)
        last = 1
        if isinstance(answer, list) and "limit" in query:
            size, page = min(int(query["limit"]), self.page_size), int(query["page"])
            last = max(1, -(-len(answer) // size))
            answer = answer[(page - 1) * size : page * size]
        return self.reply(json.dumps(answer).encode(), {"X-Pagination-Page-Count": str(last)})

    def read(self, path: str, query: dict[str, str]) -> Any:
        parts = path.strip("/").split("/")
        if parts[0] == "genres":  # public: what the settings page's check reads before sign-in
            return [{"name": "Action", "slug": "action"}]
        if parts[0] == "search":
            asked = set(re.findall(r"\w+", query["query"].lower()))
            exact = parts[-1] == "exact"
            return [
                {"score": 1, "type": one, one: row}
                for one in parts[1].split(",") for row in self.catalog[one]
                if (row["title"].lower() == query["query"].lower() if exact
                    else asked <= set(re.findall(r"\w+", row["title"].lower())))
            ]  # fmt: skip
        one = {"movies": "movie", "shows": "show"}[next(p for p in parts if p in MANY)]
        if "progress" in parts:
            seen = {p["ep"]: p["watched_at"] for p in self.plays if p["trakt"] == int(parts[1])}
            aired = self.episodes[int(parts[1])]
            seasons = [{
                "number": s, "aired": 1, "completed": 0,
                "episodes": [{"number": e, "completed": (s, e) in seen}
                             for season, e in aired if season == s],
            } for s in sorted({s for s, _ in aired})]  # fmt: skip
            return {"aired": len(aired), "completed": len(seen), "seasons": seasons,
                    "last_watched_at": max(seen.values(), default=None)}  # fmt: skip
        if "history" in parts:
            only = int(parts[-1]) if parts[-1].isdigit() else None
            rows = [p for p in self.plays if p["kind"] == one and only in (None, p["trakt"])
                    and p["watched_at"] >= query.get("start_at", "")]  # fmt: skip
            return [
                {"id": p["id"], "watched_at": p["watched_at"], "action": "watch",
                 "type": "movie" if one == "movie" else "episode", one: self.of(one, p["trakt"])}
                | ({"episode": {"season": p["ep"][0], "number": p["ep"][1]}} if one == "show"
                   else {})
                for p in sorted(rows, key=lambda p: p["watched_at"], reverse=True)
            ]  # fmt: skip
        if "ratings" in parts:
            return [{"rating": r, "rated_at": stamp(NOW), "type": one, one: self.of(one, i)}
                    for i, r in self.rated[one].items()]  # fmt: skip
        if "watchlist" in parts:
            return [{"id": 1, "rank": 1, "listed_at": at, "type": one, one: self.of(one, i)}
                    for i, at in self.listed[one].items()]  # fmt: skip
        images = {"poster": [f"pictures.trakt.tv/{one}-{parts[1]}.jpg.webp"]}
        return {**self.of(one, int(parts[1])), "images": images}

    def write(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        added = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
        if path == "/sync/history/remove":
            self.plays = [p for p in self.plays if p["id"] not in body["ids"]]
            return {"deleted": added, "not_found": {}}
        for many, rows in body.items():
            one = {"movies": "movie", "shows": "show"}[many]
            for row in rows:
                trakt_id = row["ids"]["trakt"]
                if path == "/sync/history" and one == "movie":
                    self.play(one, trakt_id, datetime.fromisoformat(row["watched_at"]))
                    self.listed[one].pop(trakt_id, None)
                    added["movies"] += 1
                elif path == "/sync/history":
                    for season in row["seasons"]:
                        for e in season["episodes"]:
                            at = datetime.fromisoformat(e["watched_at"])
                            self.play(one, trakt_id, at, (season["number"], e["number"]))
                            added["episodes"] += 1
                elif path == "/sync/ratings":
                    assert type(row["rating"]) is int and 1 <= row["rating"] <= 10
                    self.rated[one][trakt_id] = row["rating"]
                elif path == "/sync/ratings/remove":
                    self.rated[one].pop(trakt_id)
                else:
                    assert path == "/sync/watchlist"
                    self.listed[one][trakt_id] = stamp(NOW)
        return {"added": {} if self.silent else added, "not_found": {}}

    def of(self, one: str, trakt_id: int) -> dict[str, Any]:
        return next(row for row in self.catalog[one] if row["ids"]["trakt"] == trakt_id)

    @staticmethod
    def body(request: urllib.request.Request) -> dict[str, Any]:
        return json.loads(cast(bytes, request.data))

    @staticmethod
    def reply(raw: bytes, headers: dict[str, str] | None = None) -> io.BytesIO:
        answer = io.BytesIO(raw)
        cast(Any, answer).headers = headers or {}
        return answer

    @staticmethod
    def error(code: int, headers: dict[str, str]) -> urllib.error.HTTPError:
        sent = Message()
        for name, value in headers.items():
            sent[name] = value
        return urllib.error.HTTPError("https://api.trakt.tv", code, "no", sent, io.BytesIO(b""))

    def posted(self) -> list[tuple[str, dict[str, Any]]]:
        return [(urlsplit(c.full_url).path, self.body(c))
                for c in self.calls if c.get_method() == "POST"]  # fmt: skip


MANY = ("movies", "shows")


class Clock:
    """The clock a run waits on: ``slept`` is every wait, none of them real."""

    def __init__(self) -> None:
        self.now, self.slept = 100.0, []

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


@pytest.fixture
def trakt(monkeypatch: pytest.MonkeyPatch) -> FakeTrakt:
    fake = FakeTrakt()
    monkeypatch.setenv("GLUEOS_TIMEZONE", "UTC")
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(time, "sleep", fake.sleep)
    monkeypatch.setattr(time, "monotonic", lambda: fake.now)
    return fake


@pytest.fixture
def on(
    conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin turned on and signed in, with no app around it."""
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"client_id": CLIENT})
    autonomy.set_tier(conn, CLASS, "auto", Policy())
    sign_in(conn)


@pytest.fixture
async def client(
    conn: sqlite3.Connection, trakt: FakeTrakt, make_client: MakeClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:  # fmt: skip
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    async with make_client() as started:
        config = {"config": {"client_id": CLIENT}}
        reply = await started.post(f"/api/v1/plugins/{ID}/enable", json=config)
        assert reply.status_code == 200, reply.text  # which sets trakt_record to auto
        said = reply.json()["check"]
        assert said["parts"] == [{"id": "trakt", "title": "Trakt", "ok": False,
                                  "says": "Connect your Trakt account"}], said  # fmt: skip
        trakt.calls.clear()  # the check's one call: the tests count what comes after
        sign_in(conn)
        yield started


def sign_in(conn: sqlite3.Connection) -> None:
    made = oauth.Connection(client_id=CLIENT, access_token=TOKEN, refresh_token="refresh-1",
                            redirect_uri="https://gluos.example/callback")  # fmt: skip
    oauth.connect(conn, ID, made)


def token_endpoint(monkeypatch: pytest.MonkeyPatch, status: int, **body: Any) -> list[dict]:
    asked: list[dict] = []

    def respond(_: Any, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://auth.trakt.tv/oauth/token"
        asked.append(json.loads(request.content))
        return httpx.Response(status, json=body)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    return asked


def call(conn: sqlite3.Connection, tool: str, **args: Any) -> Any:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": f"trakt__{tool}", "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return text if answer["result"]["isError"] else json.loads(text)


def film(conn: sqlite3.Connection, tool: str = "record", **args: Any) -> Any:
    return call(conn, tool, **{"kind": "film", "title": "Dune: Part Three", **args})


async def undo(client: httpx.AsyncClient, answer: dict[str, Any]) -> httpx.Response:
    back = answer["undo"]
    return await client.post(
        f"/api/v1/plugins/{ID}/run",
        json={"trigger": f"tool:{back['tool']}", "input": back["args"]},
    )


# --- record ---


def test_records_a_film_today_with_its_rating(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt, clock: Clock
) -> None:
    answer = film(conn, title="dune: part three", rating=9)
    (play,) = trakt.plays
    assert answer == {
        "done": "Marked Dune: Part Three (2026) as watched today in Trakt", "recorded": True,
        "undo": {"tool": "unrecord", "args": {
            "kind": "film", "id": 3, "title": "Dune: Part Three (2026)", "entries": [play["id"]],
            "rating": None}},
    }  # fmt: skip
    assert [path for path, _ in trakt.posted()] == ["/sync/history", "/sync/ratings"]
    assert trakt.posted()[1][1] == {"movies": [{"ids": {"trakt": 3}, "rating": 9}]}
    assert play["watched_at"][:10] == TODAY
    assert clock.slept == [1.0]  # one write a second


def test_a_search_escapes_what_trakt_reads_as_an_operator(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    film(conn, "lookup")
    asked = [parse_qs(urlsplit(c.full_url).query)["query"][0] for c in trakt.calls[:2]]
    assert asked == ["Dune: Part Three", r"Dune\: Part Three"]


def test_a_day_is_sent_as_its_noon_and_said(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLUEOS_TIMEZONE", "Europe/Madrid")
    answer = film(conn, date="2024-03-03")
    assert trakt.plays[0]["watched_at"] == "2024-03-03T11:00:00.000Z"
    assert answer["done"] == "Marked Dune: Part Three (2026) as watched on 3 Mar 2024 in Trakt"


def test_a_half_rating_is_said_back_and_never_rounded(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    left = " (your rating of 8.5 was left out: Trakt takes whole numbers from 1 to 10)"
    answer = film(conn, rating=8.5)
    assert answer["done"] == f"Marked Dune: Part Three (2026) as watched today in Trakt{left}"
    assert answer["recorded"] is True and "rating" not in answer["undo"]["args"]
    again = film(conn, rating=8.5)
    assert again == {"done": "Dune: Part Three (2026) was already marked as watched in Trakt"
                             f" on {TODAY}{left}", "recorded": False}  # fmt: skip
    assert film(conn, rating=0)["recorded"] is False
    assert film(conn, rating=8.0)["done"].startswith("Added your rating of 8 to")
    assert trakt.rated["movie"] == {3: 8}


def test_a_title_trakt_cannot_match_is_reported_not_guessed(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    assert film(conn, title="Dune 3") == {
        "done": "Nothing in Trakt is called Dune 3: the closest are Dune (2021),"
                " Dune: Part Three (2026)",
        "candidates": [{"title": "Dune", "kind": "film", "year": 2021},
                       {"title": "Dune: Part Three", "kind": "film", "year": 2026}],
        "recorded": False, "not_done": ["kind", "title"],
    }  # fmt: skip
    trakt.catalog["movie"].append(item(2, "Dune", 1984))
    assert film(conn, title="Dune")["done"] == (
        "Didn't record Dune in Trakt: several titles match (Dune (2021), Dune (1984));"
        " a year would tell"
    )
    assert film(conn, "plan", title="Blabla")["done"] == (
        "Didn't add Blabla to your Trakt list: no title there matches it"
    )
    assert film(conn, "lookup", title="Blabla") == {
        "done": "Couldn't look Blabla up in Trakt: no title there matches it", "found": False,
    }  # fmt: skip
    assert trakt.posted() == []
    named = film(conn, title="Dune 3", catalog_title="Dune: Part Three")
    assert named["done"] == (
        "Marked Dune: Part Three (2026) as watched today in Trakt, from Dune 3"
    )


def test_a_film_already_watched_is_said_and_another_day_is_a_rewatch(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    trakt.play("movie", 3, datetime(2026, 3, 2, 21, tzinfo=UTC))
    trakt.rated["movie"][3] = 8
    said = "Dune: Part Three (2026) was already marked as watched in Trakt on 2026-03-02"
    assert film(conn) == {"done": said, "recorded": False}
    assert film(conn, date="2026-03-02", rating=9) == {
        "done": f"{said} and keeps its rating of 8", "recorded": False,
    }  # fmt: skip
    changed = film(conn, rating=9, replace_rating=True)
    assert changed["done"] == (
        "Changed your rating of Dune: Part Three (2026) from 8 to 9 in Trakt"
    )
    assert changed["undo"]["args"]["rating"] == 8 and "entries" not in changed["undo"]["args"]
    rewatch = film(conn, date="2025-04-01", rating=5)
    assert rewatch["done"] == ("Marked Dune: Part Three (2026) as watched on 1 Apr 2025 in Trakt,"
                               " which keeps its rating of 9")  # fmt: skip
    assert len(rewatch["undo"]["args"]["entries"]) == 1 and len(trakt.plays) == 2


def test_an_undated_play_may_be_the_same_viewing(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    trakt.play("movie", 3, datetime(1970, 1, 1, tzinfo=UTC))
    assert film(conn, date="2026-04-01") == {
        "done": "Dune: Part Three (2026) was already marked as watched in Trakt", "recorded": False,
    }  # fmt: skip


def test_a_series_is_marked_by_the_episodes_not_watched_yet(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    trakt.play("show", 7, datetime(2026, 2, 1, tzinfo=UTC), (1, 1))
    series = {"kind": "series", "title": "Paper Boats"}
    assert call(conn, "lookup", **series)["done"] == (
        "Paper Boats (2022) is in Trakt: in progress, 1 of 3 episodes, last on 2026-02-01"
    )
    answer = call(conn, "record", **series, rating=7)
    assert answer["done"] == "Marked Paper Boats (2022) as watched today in Trakt"
    (sent,) = trakt.posted()[0][1]["shows"]
    assert [(s["number"], [e["number"] for e in s["episodes"]]) for s in sent["seasons"]] == [
        (1, [2]), (2, [1]),
    ]  # fmt: skip
    assert answer["undo"]["args"]["entries"] == [p["id"] for p in trakt.plays[1:]]
    assert trakt.rated["show"] == {7: 7}
    again = call(conn, "record", **series, date="2026-05-05")
    assert again["recorded"] is False and len(trakt.plays) == 3
    trakt.episodes[7] = []
    trakt.plays.clear()
    assert "no episode of it has aired" in call(conn, "record", **series)["done"]


def test_no_undo_is_offered_when_trakt_does_not_show_what_it_added(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = trakt.read
    monkeypatch.setattr(trakt, "read", lambda p, q: [] if "/history/" in p else read(p, q))
    answer = film(conn, rating=9)
    assert answer == {"done": "Marked Dune: Part Three (2026) as watched today in Trakt",
                      "recorded": True}  # fmt: skip


def test_a_play_that_went_in_is_said_even_when_its_rating_did_not(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = trakt.write

    def broken(path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "/sync/ratings":
            raise trakt.error(503, {})
        return write(path, body)

    monkeypatch.setattr(trakt, "write", broken)
    answer = film(conn, rating=9)
    assert answer["done"] == ("Marked Dune: Part Three (2026) as watched today in Trakt,"
                              " but not its rating: Trakt answered 503")  # fmt: skip
    assert answer["undo"]["args"]["entries"] == [trakt.plays[0]["id"]]


def test_what_trakt_did_not_take_is_a_failure(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    trakt.silent = True
    assert "Trakt did not take Dune: Part Three (2026) as watched" in film(conn)


# --- plan, lookup and recent ---


def test_plan_puts_a_title_on_the_watchlist_once(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    assert film(conn, "plan") == {
        "done": "Added Dune: Part Three (2026) to your Trakt list of what to watch",
        "planned": True,
    }  # fmt: skip
    assert trakt.posted() == [("/sync/watchlist", {"movies": [{"ids": {"trakt": 3}}]})]
    assert film(conn, "plan")["done"] == (
        "Dune: Part Three (2026) is already on your list in Trakt"
    )
    assert film(conn, "lookup")["status"] == "planned"
    trakt.play("movie", 3, NOW)
    assert "already marked as watched" in film(conn, "plan")["done"]


def test_a_full_watchlist_is_said(conn: sqlite3.Connection, on: None, trakt: FakeTrakt) -> None:
    def full(path: str, body: dict[str, Any]) -> dict[str, Any]:
        raise trakt.error(420, {})

    cast(Any, trakt).write = full
    assert film(conn, "plan") == {
        "done": "Didn't add Dune: Part Three (2026): your Trakt list is full", "planned": False,
    }  # fmt: skip


def test_lookup_reads_every_page_of_the_ratings(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    assert film(conn, "lookup") == {
        "done": "Dune: Part Three (2026) is not in your Trakt history", "found": True,
        "in_history": False, "title": "Dune: Part Three", "year": 2026, "status": "none",
    }  # fmt: skip
    trakt.play("movie", 3, datetime(2026, 3, 2, 21, tzinfo=UTC))
    trakt.play("movie", 3, datetime(2025, 1, 10, 21, tzinfo=UTC))
    trakt.rated["movie"], trakt.page_size = {1: 6, 3: 9}, 1
    assert film(conn, "lookup") == {
        "done": "Dune: Part Three (2026) is in Trakt: watched 2 times, last on 2026-03-02, rated 9",
        "found": True, "in_history": True, "title": "Dune: Part Three", "year": 2026,
        "status": "completed", "rating": 9, "finished": "2026-03-02", "times": 2,
    }  # fmt: skip
    assert trakt.posted() == []


def test_recent_lists_films_and_each_series_once(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    trakt.play("show", 7, datetime(2026, 5, 1, tzinfo=UTC), (1, 1))
    trakt.play("show", 7, datetime(2026, 5, 3, tzinfo=UTC), (1, 2))
    trakt.play("movie", 1, datetime(2026, 5, 2, tzinfo=UTC))
    trakt.play("movie", 3, datetime(2025, 5, 2, tzinfo=UTC))
    trakt.rated["movie"][1] = 8
    boats = {"kind": "series", "title": "Paper Boats", "year": 2022, "episode": "S1 E2",
             "date": "2026-05-03"}  # fmt: skip
    dune = {"kind": "film", "title": "Dune", "year": 2021, "date": "2026-05-02", "rating": 8}
    assert call(conn, "recent", since="2026-01-01") == {
        "done": "Read the last 2 watched in Trakt since 2026-01-01", "items": [boats, dune],
    }  # fmt: skip
    assert call(conn, "recent", limit=1)["items"] == [boats]
    assert len(call(conn, "recent", kind="film")["items"]) == 2
    trakt.plays.clear()
    assert call(conn, "recent") == {"done": "Trakt holds nothing watched", "items": []}


# --- Autonomy, limits and the sign-in ---


def test_autonomy_can_refuse_a_write_before_any_request(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    autonomy.set_tier(conn, CLASS, "approved_only", Policy())
    assert film(conn) == {
        "done": "Didn't record Dune: Part Three in Trakt: Trakt record asks first in Autonomy",
        "recorded": False,
    }  # fmt: skip
    autonomy.set_tier(conn, CLASS, "never", Policy())
    assert film(conn, "plan")["done"] == ("Didn't add Dune: Part Three to your Trakt list:"
                                          " Trakt record is turned off in Autonomy")  # fmt: skip
    assert trakt.calls == []
    assert film(conn, "lookup")["found"] is True


def test_a_429_is_waited_for_and_a_long_one_is_said(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt, clock: Clock
) -> None:
    trakt.refuse = [(429, {"Retry-After": "7"}), (429, {})]
    assert film(conn, "lookup")["found"] is True
    assert clock.slept == [7.0, 14.0]  # what it asks, and longer when it does not say
    trakt.refuse = [(429, {"Retry-After": "120"})]
    assert "Trakt asks for 120 seconds before the next request" in film(conn, "lookup")


def test_a_refused_app_and_a_plugin_not_connected_say_what_to_do(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt
) -> None:
    trakt.refuse = [(403, {})]
    assert "Trakt refused the client ID in this connector's settings" in film(conn, "lookup")
    oauth.disconnect(conn, ID)
    trakt.calls.clear()
    assert "Trakt is not connected: press Connect" in film(conn, "lookup")
    assert trakt.calls == []


def test_a_refused_token_is_renewed_once_and_an_ended_sign_in_asks_to_connect_again(
    conn: sqlite3.Connection, on: None, trakt: FakeTrakt, monkeypatch: pytest.MonkeyPatch
) -> None:
    trakt.token = "access-token-2"
    asked = token_endpoint(monkeypatch, 200, access_token="access-token-2", token_type="bearer",
                           refresh_token="refresh-2", expires_in=604800)  # fmt: skip
    assert film(conn, "lookup")["found"] is True
    assert asked == [{"client_id": CLIENT, "grant_type": "refresh_token",
                      "refresh_token": "refresh-1",
                      "redirect_uri": "https://gluos.example/callback"}]  # fmt: skip
    trakt.token = "access-token-3"
    token_endpoint(monkeypatch, 400, error="invalid_grant", error_description="ended")
    said = film(conn, "lookup")
    assert "Trakt no longer has access to your account. Connect again." in said
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    view = oauth.view(conn, plugin)
    assert view is not None and view.state == "expired"
    kept = repr([tuple(r) for t in ("runs", "source_health", "plugin_records")
                 for r in conn.execute(f"SELECT * FROM {t}")])  # fmt: skip
    assert "access-token" not in kept and "refresh-" not in kept and CLIENT not in kept


# --- Undo ---


async def test_undo_takes_out_the_one_entry_and_puts_the_rest_back(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock
) -> None:
    trakt.play("movie", 3, datetime(2025, 1, 10, 21, tzinfo=UTC))
    trakt.rated["movie"][3], trakt.listed["movie"][3] = 6, stamp(NOW)
    before = copy.deepcopy((trakt.plays, trakt.rated))
    note = await place(client)
    answer = film(conn, date=TODAY, rating=9, replace_rating=True)
    assert len(trakt.plays) == 2 and trakt.rated["movie"][3] == 9 and not trakt.listed["movie"]
    done = await undo(client, answer)
    assert done.json()["result"] == {
        "done": "Took Dune: Part Three (2026) back out of your Trakt"
    }  # fmt: skip
    assert (trakt.plays, trakt.rated) == before and 3 in trakt.listed["movie"]
    assert card(conn, note)["holds"]["text"] == "Watched 10 Jan 2025 · **6 / 10**"


async def test_undo_of_a_rating_alone_leaves_the_plays(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock
) -> None:
    trakt.play("movie", 3, NOW)
    done = await undo(client, film(conn, rating=9))
    assert done.json()["result"]["done"] == (
        "Put Dune: Part Three (2026) back as it was in your Trakt"
    )
    assert trakt.rated["movie"] == {} and len(trakt.plays) == 1


async def test_undo_raises_while_autonomy_refuses(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock
) -> None:
    answer = film(conn)
    autonomy.set_tier(conn, CLASS, "never", Policy())
    refused = (await undo(client, answer)).json()
    assert refused["run"]["status"] == "error" and len(trakt.plays) == 1
    assert refused["health"]["message"] == "Trakt record is turned off in Autonomy"


# --- the @ menu ---


async def entries(client: httpx.AsyncClient, q: str) -> list[dict[str, Any]]:
    got = await client.get(MENTIONS, params={"q": q})
    offered = [p for p in got.json()["plugins"] if p["id"] == ID]
    return offered[0]["entries"] if offered else []


async def test_the_menu_says_what_trakt_holds_of_each_title(
    client: httpx.AsyncClient, trakt: FakeTrakt
) -> None:
    trakt.play("movie", 1, datetime(2024, 3, 3, 12, tzinfo=UTC))
    trakt.rated["movie"][1] = 9
    first, second = await entries(client, "dune")
    assert (first["title"], first["subtitle"]) == (
        "Dune",
        "Film · 2021 · Watched 3 Mar 2024 · 9 / 10",
    )
    assert first["actions"] == [] and first["image"] is None  # Trakt's pictures may not be loaded
    assert second["subtitle"] == "Film · 2026 · Not in your Trakt"
    assert second["place"] == {"label": "Place its card", "view": "card", "params": DUNE}
    assert [(a["action"], a["label"], a["input"]) for a in second["actions"]] == [
        ("plan", "Plan to watch", DUNE), ("record", "Mark watched", DUNE),
    ]  # fmt: skip
    assert len(trakt.calls) == 5 and trakt.posted() == []
    trakt.play("show", 7, NOW)
    (boats,) = await entries(client, "paper boats")
    assert boats["subtitle"] == "Series · 2022 · In progress · 1 of 3 episodes"
    assert [a["action"] for a in boats["actions"]] == ["record"]


async def test_the_menu_waits_for_nothing_and_offers_nothing_unconnected(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock
) -> None:
    trakt.refuse = [(429, {"Retry-After": "1"})]
    assert await entries(client, "dune") == [] and clock.slept == []
    oauth.disconnect(conn, ID)
    trakt.calls.clear()
    assert await entries(client, "dune") == [] and trakt.calls == []


async def opened(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """The entries of the plugin opened in the bar, before a word is typed."""
    got = await client.get(MENTIONS, params={"q": "", "plugin": ID})
    assert got.status_code == 200, got.text
    offered = [p for p in got.json()["plugins"] if p["id"] == ID]
    return offered[0]["entries"] if offered else []


async def test_opened_with_no_words_the_menu_offers_what_was_watched_last(
    client: httpx.AsyncClient, trakt: FakeTrakt
) -> None:
    trakt.play("show", 7, datetime(2026, 5, 1, tzinfo=UTC), (1, 1))
    trakt.play("show", 7, datetime(2026, 5, 3, tzinfo=UTC), (1, 2))
    trakt.play("movie", 1, datetime(2026, 5, 2, 12, tzinfo=UTC))
    trakt.rated["movie"][1] = 8
    boats, dune = await opened(client)
    assert (boats["title"], boats["subtitle"]) == (
        "Paper Boats", "Series · 2022 · In progress · 2 of 3 episodes",
    )  # fmt: skip
    assert [a["action"] for a in boats["actions"]] == ["record"]  # as the words' answer offers
    assert dune["subtitle"] == "Film · 2021 · Watched 2 May 2026 · 8 / 10" and not dune["actions"]
    assert dune["place"]["view"] == "card" and trakt.posted() == []
    for n in range(8):
        trakt.catalog["movie"].append(item(100 + n, f"Film {n}", 2020))
        trakt.play("movie", 100 + n, datetime(2026, 6, 1 + n, tzinfo=UTC))
    assert [e["title"] for e in await opened(client)] == [f"Film {n}" for n in (7, 6, 5, 4, 3)]


async def test_opened_with_no_words_trakt_empty_down_or_unconnected_offers_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock
) -> None:
    assert await opened(client) == []
    trakt.refuse = [(500, {})]
    assert await opened(client) == [] and clock.slept == []
    oauth.disconnect(conn, ID)
    assert await opened(client) == []


async def test_the_menus_actions_act_on_the_title_the_entry_named(
    client: httpx.AsyncClient, trakt: FakeTrakt, clock: Clock
) -> None:
    note = await place(client)
    trakt.calls.clear()

    async def press_entry(action: str, given: Any) -> httpx.Response:
        return await client.post(
            f"/api/v1/plugins/{ID}/actions/{action}/writing",
            json={"object_id": note, "text": "Dune with Laura", "input": given},
        )

    assert (await press_entry("plan", DUNE)).json()["result"]["planned"] is True
    assert (await press_entry("record", DUNE)).json()["result"]["recorded"] is True
    assert not [c for c in trakt.calls if "/search/" in c.full_url]
    assert (await press_entry("record", {"title": "Dune"})).status_code == 502


# --- the card ---


async def place(client: httpx.AsyncClient, params: dict[str, Any] | None = None) -> str:
    block = {"id": "b7", "type": "plugin_view", "plugin": ID, "view": "card",
             "label": "Dune: Part Three", "params": params or DUNE}  # fmt: skip
    note = {"kind": "note", "title": "Film night", "blocks": {"version": 1, "blocks": [block]}}
    made = await client.post(OBJECTS, json=note)
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


def card(conn: sqlite3.Connection, object_id: str) -> dict[str, Any]:
    (drawn,) = surfaces.list_surfaces(conn, slot=plugin_blocks.SLOT, target_object_id=object_id)
    return {c["id"]: c for c in cast(list[dict[str, Any]], drawn.a2ui_components)}


async def press(client: httpx.AsyncClient, action: str, **context: Any) -> dict[str, Any]:
    sent = {"userAction": {"name": f"{ID}.{action}", "context": {"block": "b7", **context},
                           "surfaceId": f"plugin:{ID}:object.block:b7"}}  # fmt: skip
    done = await client.post("/api/v1/actions", json=sent)
    assert done.status_code == 200, done.text
    return dict(done.json()["result"])


async def test_the_cards_buttons_mark_and_rate_and_draw_it_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, clock: Clock
) -> None:
    note = await place(client)
    drawn = card(conn, note)
    assert (drawn["title"]["text"], drawn["about"]["text"]) == ("Dune: Part Three", "Film · 2026")
    assert drawn["holds"]["text"] == "Not in your Trakt"
    assert (drawn["act_label"]["text"], drawn["act"]["variant"]) == ("Mark watched", "primary")
    assert drawn["open_label"]["text"] == "Open in Trakt"
    assert drawn["open"]["address"] == "https://app.trakt.tv/movies/dune-part-three-2026"

    assert (await press(client, "mark-done"))["recorded"] is True
    drawn = card(conn, note)
    assert (drawn["holds"]["text"], drawn["sign"]["tone"]) == ("Watched today", "done")
    assert drawn["act_label"]["text"] == "Change rating" and "variant" not in drawn["act"]
    assert (await press(client, "mark-done"))["recorded"] is False and len(trakt.plays) == 1

    await press(client, "change-rating")
    drawn = card(conn, note)
    assert [drawn[f"r{n}_label"]["text"] for n in range(1, 11)] == [str(n) for n in range(1, 11)]
    assert (await press(client, "rate", rating=9))["recorded"] is True
    assert trakt.rated["movie"] == {3: 9} and len(trakt.plays) == 1
    assert card(conn, note)["holds"]["text"] == "Watched today · **9 / 10**"


async def test_a_press_autonomy_refuses_stops_asking_for_a_rating(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt
) -> None:
    trakt.play("movie", 3, NOW)
    note = await place(client)
    await press(client, "change-rating")
    autonomy.set_tier(conn, CLASS, "never", Policy())
    assert (await press(client, "rate", rating=9))["recorded"] is False
    assert "acts" in card(conn, note) and "rate_label" not in card(conn, note)
    assert trakt.posted() == []


async def test_a_poster_is_kept_here_while_a_card_shows_it(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt
) -> None:
    note = await place(client)
    poster = card(conn, note)["poster"]
    assert poster["url"] == f"/api/v1/plugins/{ID}/files/film-3.webp"
    assert (poster["variant"], poster["fit"]) == ("poster", "contain")
    assert (await client.get(poster["url"])).content == WEBP

    async def cron() -> None:
        ran = await client.post(f"/api/v1/plugins/{ID}/run", json={"trigger": "cron:0"})
        assert ran.status_code == 200, ran.text

    trakt.play("movie", 3, NOW - timedelta(days=400))  # changed in Trakt itself
    await cron()
    assert card(conn, note)["holds"]["text"].startswith("Watched ")
    assert len([c for c in trakt.calls if "pictures" in c.full_url]) == 1  # not fetched again

    await client.patch(f"{OBJECTS}/{note}", json={"blocks": {"version": 1, "blocks": []}})
    await cron()
    assert blobs.plugin_file_names(ID) == []
    assert conn.execute("SELECT count(*) FROM plugin_records").fetchone()[0] == 0


@pytest.mark.parametrize("picture", [None, b"<html>blocked</html>"])
async def test_a_card_is_drawn_without_a_picture_it_cannot_have(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt, picture: bytes | None
) -> None:
    trakt.picture = picture
    drawn = card(conn, await place(client))
    assert "poster" not in drawn and drawn["holds"]["text"] == "Not in your Trakt"


async def test_a_series_card_counts_its_episodes(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt
) -> None:
    trakt.play("show", 7, NOW)
    boats = {"kind": "series", "id": 7, "slug": "paper-boats-2022", "title": "Paper Boats"}
    drawn = card(conn, await place(client, boats))
    assert drawn["holds"]["text"] == "In progress · 1 of 3 episodes"
    assert drawn["open"]["address"] == "https://app.trakt.tv/shows/paper-boats-2022"


# --- the page ---


async def test_the_page_carries_trakts_line_and_connects_with_a_client_id_alone(
    client: httpx.AsyncClient, conn: sqlite3.Connection, trakt: FakeTrakt
) -> None:
    oauth.disconnect(conn, ID)
    shown = next(p for p in (await client.get("/api/v1/plugins")).json() if p["id"] == ID)
    assert "Gluos uses Trakt but is not endorsed or certified by Trakt" in shown["description"]
    callback = f"http://test/api/v1/plugins/{ID}/oauth/callback"
    assert shown["connection"] == {
        "ready": True, "state": "none", "account": None, "redirect_address": callback
    }  # fmt: skip
    url = (await client.post(f"/api/v1/plugins/{ID}/oauth/connect")).json()["url"]
    asked = parse_qs(urlsplit(url).query)
    assert url.startswith("https://auth.trakt.tv/oauth/authorize?") and "scope" not in asked
    assert asked["client_id"] == [CLIENT] and asked["code_challenge_method"] == ["S256"]


@pytest.mark.parametrize("tool", ["record", "plan"])
async def test_a_capture_leaves_the_films_live_card_in_its_note(
    client: httpx.AsyncClient,
    trakt: FakeTrakt,
    harness: FakeHarness,
    tool: str,
) -> None:
    rating = {"rating": 9} if tool == "record" else {}
    asked = {"kind": "film", "title": "Dune 3", "catalog_title": "Dune: Part Three", **rating}
    harness.plan = [(f"trakt__{tool}", asked)]
    note_id = str((await ingest(client, "I watched Dune 3, a 9 for me"))["id"])
    note = (await client.get(f"{OBJECTS}/{note_id}")).json()
    (card,) = [b for b in note["blocks"]["blocks"] if b["type"] == plugin_blocks.TYPE]
    assert (card["plugin"], card["label"], card["params"]) == (ID, "Dune: Part Three", DUNE)
    drawn = json.dumps(note["block_surfaces"])
    assert ("9 / 10" if tool == "record" else "On your list") in drawn


# --- the head of a note (PLG.70) ---


def head(conn: sqlite3.Connection, object_id: str) -> Any:
    found = surfaces.list_surfaces(conn, slot="object.head", target_object_id=object_id)
    return found[0] if found else None


def kept(conn: sqlite3.Connection, collection: str) -> int:
    rows = conn.execute("SELECT count(*) FROM plugin_records WHERE collection = ?", (collection,))
    return int(rows.fetchone()[0])


async def capture(client: httpx.AsyncClient, harness: FakeHarness, tool: str) -> str:
    rating = {"rating": 9} if tool == "record" else {}
    asked = {"kind": "film", "title": "Dune 3", "catalog_title": "Dune: Part Three", **rating}
    harness.plan = [(f"trakt__{tool}", asked)]
    return str((await ingest(client, "I watched Dune 3, a 9 for me"))["id"])


@pytest.mark.parametrize("tool", ["record", "plan"])
async def test_a_capture_puts_the_films_card_at_the_head_of_its_note(
    client: httpx.AsyncClient, conn: sqlite3.Connection, harness: FakeHarness, tool: str
) -> None:
    note_id = await capture(client, harness, tool)
    row = head(conn, note_id)
    assert (row.surface_id, row.producer) == (f"plugin:{ID}:object.head:{note_id}", f"plugin:{ID}")
    (block,) = surfaces.list_surfaces(conn, slot=plugin_blocks.SLOT, target_object_id=note_id)
    assert row.a2ui_components == block.a2ui_components  # the very card of the block
    drawn = {c["id"]: c for c in row.a2ui_components}
    assert drawn["title"]["text"] == "Dune: Part Three" and drawn["about"]["text"] == "Film · 2026"
    assert drawn["poster"]["url"] == f"/api/v1/plugins/{ID}/files/film-3.webp"
    said = "Watched today · **9 / 10**" if tool == "record" else "On your list since today"
    assert drawn["holds"]["text"] == said
    assert (kept(conn, "asked"), kept(conn, "heads")) == (0, 1)


async def test_a_card_placed_from_the_menu_heads_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    note = await place(client)
    assert card(conn, note)["title"]["text"] == "Dune: Part Three" and head(conn, note) is None


async def test_the_head_is_kept_live_and_goes_with_its_title(
    client: httpx.AsyncClient, conn: sqlite3.Connection, harness: FakeHarness, trakt: FakeTrakt
) -> None:
    note_id = await capture(client, harness, "plan")

    async def cron() -> None:
        ran = await client.post(f"/api/v1/plugins/{ID}/run", json={"trigger": "cron:0"})
        assert ran.status_code == 200, ran.text

    trakt.play("movie", 3, NOW - timedelta(days=400))  # changed in Trakt itself
    await cron()
    drawn = {c["id"]: c for c in head(conn, note_id).a2ui_components}
    assert drawn["holds"]["text"].startswith("Watched ")

    note = (await client.get(f"{OBJECTS}/{note_id}")).json()
    left = [b for b in note["blocks"]["blocks"] if b["type"] != plugin_blocks.TYPE]
    await client.patch(f"{OBJECTS}/{note_id}", json={"blocks": {"version": 1, "blocks": left}})
    await cron()
    assert head(conn, note_id) is None
    assert conn.execute("SELECT count(*) FROM plugin_records").fetchone()[0] == 0


async def test_a_head_another_holds_is_left_alone(
    client: httpx.AsyncClient, conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    answer = film(conn)
    assert answer["recorded"] is True and "head" not in json.dumps(answer)
    assert kept(conn, "asked") == 1
    note = (await client.post(OBJECTS, json={"kind": "note", "title": "Film night"})).json()["id"]
    theirs = [{"id": "root", "component": "Text", "text": "Someone else's"}]
    body = {"slot": "object.head", "components": theirs, "target_object_id": note}
    assert (await client.put(f"/api/v1/surfaces/core:object.head:{note}", json=body)).is_success
    block = {"id": "b7", "type": "plugin_view", "plugin": ID, "view": "card",
             "label": "Dune: Part Three", "params": DUNE}  # fmt: skip
    with caplog.at_level("INFO", logger=f"glueos.plugins.{ID}"):
        placed = await client.patch(
            f"{OBJECTS}/{note}", json={"blocks": {"version": 1, "blocks": [block]}}
        )  # as core leaves a run's card in its note
    assert placed.status_code == 200, placed.text
    assert card(conn, note)["holds"]["text"].startswith("Watched today")
    row = head(conn, note)
    assert (row.producer, row.a2ui_components) == ("core", theirs)
    assert "already has a head card from core" in caplog.text
    assert (kept(conn, "asked"), kept(conn, "heads")) == (0, 0)


async def test_the_heads_buttons_act_as_the_blocks_do(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    film(conn)  # as a capture's record, before its card reaches the note
    note = (await client.post(OBJECTS, json={"kind": "note", "title": "Film night"})).json()["id"]
    block = {"id": "b7", "type": "plugin_view", "plugin": ID, "view": "card",
             "label": "Dune: Part Three", "params": DUNE}  # fmt: skip
    await client.patch(f"{OBJECTS}/{note}", json={"blocks": {"version": 1, "blocks": [block]}})
    sent = {"userAction": {"name": f"{ID}.change-rating", "context": {"block": "b7"},
                           "surfaceId": f"plugin:{ID}:object.head:{note}"}}  # fmt: skip
    assert (await client.post("/api/v1/actions", json=sent)).status_code == 200
    drawn = {c["id"]: c for c in head(conn, note).a2ui_components}
    assert drawn["rate_label"]["text"] == "Rate it" and "rate_label" in card(conn, note)
    assert (await press(client, "rate", rating=8))["recorded"] is True
    drawn = {c["id"]: c for c in head(conn, note).a2ui_components}
    assert drawn["holds"]["text"] == "Watched today · **8 / 10**" and "rate_label" not in drawn
