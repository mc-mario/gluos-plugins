"""PLG.61: Floppy is the first plugin to use what PLG.59 and PLG.60 added. Its titles are offered
in the ``@`` menu while the owner writes, with what Floppy holds of each, and a film's card lives
in a note, drawn from ``schemas/catalog.json`` and kept true to Floppy.

The repo's real plugin, database, app and runtime; the stand-in Floppy of ``test_floppy_plugin``
is the only fake, given a history of its own per title so that one menu can show the three states.
"""

import importlib.util
import io
import json
import socket
import sqlite3
import urllib.request
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos.domain import autonomy, plugin_blocks, surfaces
from glueos.policy import Policy
from tests.test_floppy_plugin import (
    BASE,
    CLASS,
    TOKEN,
    Floppy,
    consumption,
    envelope,
    result,
    row,
    state,
)
from tests.test_plugins import MakeClient

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, VIEW = "floppy", "card"
OBJECTS, MENTIONS = "/api/v1/objects", "/api/v1/plugins/mentions"
MADRID = ZoneInfo("Europe/Madrid")  # the stand-in Floppy's own zone (its /api/v1/info/)
TODAY = datetime.now(MADRID).date()
THREE = {"kind": "film", "source": "tmdb", "media_id": "d3", "title": "Dune: Part Three",
         "year": 2026, "image": "https://image.example/x.jpg"}  # fmt: skip


def when(day: date) -> str:
    """Noon of ``day`` in Floppy's zone, as Floppy answers a date: UTC, whatever the hour here."""
    return datetime.combine(day, time(12), MADRID).astimezone(UTC).isoformat()


class Shelf(Floppy):
    """The stand-in Floppy with a history of its own per title, by ``media_id``, which a write
    then joins: the cards of a note are drawn from what it holds after it."""

    def __init__(self) -> None:
        super().__init__()
        self.states: dict[str, dict] = {}

    def urlopen(self, request: Any, timeout: float | None = None) -> io.BytesIO:
        path, method = urlsplit(request.full_url).path, request.get_method()
        if method == "GET" and path.endswith("/state/"):
            self.calls.append(request)  # the menu asks for every title's history at once
            return io.BytesIO(json.dumps(self.held(path.split("/")[-3])).encode())
        if method == "POST":
            body = json.loads(request.data)
            self.held(str(body["media_id"]))["consumptions"].append(
                consumption(body["status"], end=body.get("end_date"), score=body.get("score"))
            )
        if method == "PATCH":
            self.state = self.held(path.split("/")[6])
            for entry in self.state["consumptions"]:
                if entry["consumption_id"] == int(path.split("/")[-2]):
                    entry.update(json.loads(request.data))
        if method == "DELETE":
            held = self.held(path.split("/")[6])
            held["consumptions"] = [
                e for e in held["consumptions"]
                if e["consumption_id"] != int(path.split("/")[-2])
            ]  # fmt: skip
            held["tracked"] = bool(held["consumptions"])
        return super().urlopen(request, timeout)

    def held(self, media_id: str) -> dict:
        return self.states.setdefault(media_id, state())


@pytest.fixture
def shelf(monkeypatch: pytest.MonkeyPatch) -> Shelf:
    fake = Shelf()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    fake.search = envelope(
        result("Dune: Part Three", "d3", 2026),
        result("Dune", "d1", 2021),
        result("Dune: Prophecy", "dp", 2024, kind="tv"),
        result("Dune: Imperium", "di", 2021, kind="game"),
    )
    return fake


@pytest.fixture
async def client(
    conn: sqlite3.Connection, shelf: Shelf, make_client: MakeClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    async with make_client() as started:
        config = {"config": {"base_url": BASE, "token": TOKEN}}
        on = await started.post(f"/api/v1/plugins/{ID}/enable", json=config)
        assert on.status_code == 200, on.text  # which sets floppy_record to auto
        assert on.json()["check"]["ok"], on.text  # and checks the settings (PST.13)
        yield started


async def entries(client: httpx.AsyncClient, q: str) -> list[dict[str, Any]]:
    got = await client.get(MENTIONS, params={"q": q})
    assert got.status_code == 200, got.text
    offered = [p for p in got.json()["plugins"] if p["id"] == ID]
    return offered[0]["entries"] if offered else []


async def place(client: httpx.AsyncClient, params: dict[str, Any] | None = None) -> str:
    """A note holding one of Floppy's cards, as placing it from the menu writes it."""
    block = {"id": "b7", "type": "plugin_view", "plugin": ID, "view": VIEW,
             "label": "Dune: Part Three", "params": params or THREE}  # fmt: skip
    doc = {"version": 1, "blocks": [block]}
    made = await client.post(OBJECTS, json={"kind": "note", "title": "Film night", "blocks": doc})
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


def card(conn: sqlite3.Connection, object_id: str) -> dict[str, Any]:
    """The drawing of the note's one block, by component id."""
    (drawn,) = surfaces.list_surfaces(conn, slot=plugin_blocks.SLOT, target_object_id=object_id)
    assert drawn.surface_id == f"plugin:{ID}:object.block:b7"
    return {c["id"]: c for c in cast(list[dict[str, Any]], drawn.a2ui_components)}


async def press(client: httpx.AsyncClient, action: str, **context: Any) -> httpx.Response:
    envelope = {"userAction": {"name": f"{ID}.{action}", "context": {"block": "b7", **context},
                               "surfaceId": f"plugin:{ID}:object.block:b7"}}  # fmt: skip
    return await client.post("/api/v1/actions", json=envelope)


async def wrote(client: httpx.AsyncClient, action: str, note: str, **over: Any) -> dict[str, Any]:
    """An entry's action pressed in the ``@`` menu, as the client sends it."""
    done = await client.post(
        f"/api/v1/plugins/{ID}/actions/{action}/writing",
        json={"object_id": note, "text": "Dune 3 with Laura", "input": {**THREE, **over}},
    )
    assert done.status_code == 200, done.text
    return dict(done.json()["result"])


# --- the entries, while the owner writes ---


async def test_the_menu_offers_three_of_floppys_titles_best_first(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    offered = await entries(client, "dune")
    assert [e["title"] for e in offered] == ["Dune", "Dune: Part Three", "Dune: Prophecy"]
    assert [e["id"] for e in offered] == ["film:tmdb:d1", "film:tmdb:d3", "series:tmdb:dp"]
    assert offered[1]["image"] == "https://image.example/x.jpg"
    assert offered[1]["place"] == {"label": "Place its card", "view": VIEW, "params": THREE}
    searched = [c for c in shelf.calls if "/search/" in urlsplit(c.full_url).path]
    assert sorted(urlsplit(c.full_url).path for c in searched) == [
        "/api/v1/search/game/", "/api/v1/search/movie/", "/api/v1/search/tv/",
    ]  # fmt: skip
    assert all(parse_qs(urlsplit(c.full_url).query)["search"] == ["dune"] for c in searched)
    assert shelf.posted() == []  # the menu never writes


async def test_each_entry_says_what_floppy_holds_of_it(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    shelf.states = {
        "d1": state(consumption(3, end=when(date(2024, 3, 3)), score=9.0)),
        "dp": state(consumption(0, start=when(date(TODAY.year, 11, 14)))),
    }
    offered = await entries(client, "dune")
    assert [e["subtitle"] for e in offered] == [
        "Film · 2021 · Watched 3 Mar 2024 · 9 / 10",
        "Film · 2026 · Not in your Floppy",
        "Series · 2024 · On your list since 14 Nov",
    ]


async def test_a_half_rating_and_a_game_are_said_as_floppy_says_them(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    shelf.states = {"di": state(consumption(3, end=when(TODAY), score=8.5))}
    (game,) = [e for e in await entries(client, "dune imperium") if e["id"].startswith("game")]
    assert game["subtitle"] == "Game · 2021 · Played today · 8,5 / 10"


async def test_only_the_first_title_that_is_not_completed_is_acted_on(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    shelf.states = {"d1": state(consumption(3, end=when(date(2024, 3, 3))))}
    offered = await entries(client, "dune")
    assert offered[0]["actions"] == []  # it is watched: nothing to do with it here
    assert [(a["action"], a["label"], a["detail"]) for a in offered[1]["actions"]] == [
        ("plan", "Plan to watch", None),
        ("record", "Mark watched", "Today"),
    ]
    assert all(a["input"] == THREE for a in offered[1]["actions"])
    assert offered[2]["actions"] == []


async def test_a_title_on_the_list_is_only_marked_watched(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    shelf.states = {"d1": state(consumption(0))}
    first, *_ = await entries(client, "dune")
    assert [a["label"] for a in first["actions"]] == ["Mark watched"]


async def test_a_game_is_planned_to_play_not_to_watch(client: httpx.AsyncClient) -> None:
    (game,) = await entries(client, "dune imperium")
    assert [a["label"] for a in game["actions"]] == ["Plan to play", "Mark played"]


async def test_each_action_carries_its_own_sign_and_floppys_own_words(
    client: httpx.AsyncClient,
) -> None:
    """PLG.65: the menu reads as docs/mockups/plugin-at-and-block.html draws it."""
    (game,) = await entries(client, "dune imperium")
    assert [(a["icon"], a["says"]) for a in game["actions"]] == [
        ("bookmark", "and put {entry} on your list"),
        ("check-circle", "and mark {entry} played"),
    ]
    (first, *_) = await entries(client, "dune")
    assert [(a["icon"], a["says"]) for a in first["actions"]] == [
        ("bookmark", "and put {entry} on your list"),
        ("check-circle", "and mark {entry} watched"),
    ]


async def test_nothing_is_offered_while_floppy_is_not_set_up(
    conn: sqlite3.Connection, shelf: Shelf, make_client: MakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    async with make_client() as started:
        on = await started.post(f"/api/v1/plugins/{ID}/enable", json={})
        assert on.status_code in (204, 422), on.text
        assert await entries(started, "dune") == []
    assert shelf.calls == []  # nothing was asked of Floppy


async def test_words_no_title_answers_offer_nothing_and_guess_nothing(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    assert await entries(client, "blabla") == []
    assert shelf.posted() == []


def listed(title: str, media_id: str, status: int, at: str, kind: str = "movie") -> dict:
    """A row of one of Floppy's lists: finished at ``at``, or moved on at ``at`` while going."""
    done = row(title, at, "2024-05-01T00:00:00+00:00", 8.0 if status == 3 else None, kind)
    done["item"] = {**done["item"], "media_id": media_id, "image": "https://image.example/x.jpg"}
    if status == 3:
        return done
    return {**done, "status": status, "end_date": None, "progressed_at": at}


async def lately(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, shelf: Shelf,
                 lists: dict[tuple[str, str], list[dict]]) -> list[dict[str, Any]]:  # fmt: skip
    """The entries of the plugin opened in the bar with no words, Floppy's lists by kind and
    status."""

    def answer(request: Any, timeout: float | None = None) -> io.BytesIO:
        url = urlsplit(request.full_url)
        if request.get_method() == "GET" and url.path.startswith("/api/v1/media/") \
                and url.path.count("/") == 5:  # fmt: skip
            shelf.calls.append(request)
            asked = parse_qs(url.query)
            found = lists.get((url.path.split("/")[4], asked["status"][0]), [])
            return io.BytesIO(json.dumps(envelope(*found[: int(asked["limit"][0])])).encode())
        return shelf.urlopen(request, timeout)

    monkeypatch.setattr(urllib.request, "urlopen", answer)
    got = await client.get(MENTIONS, params={"q": "", "plugin": ID})
    assert got.status_code == 200, got.text
    offered = [p for p in got.json()["plugins"] if p["id"] == ID]
    return offered[0]["entries"] if offered else []


async def test_opened_with_no_words_it_offers_what_is_going_then_what_was_finished_last(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, shelf: Shelf
) -> None:
    offered = await lately(client, monkeypatch, shelf, {
        ("tv", "1"): [listed("Severance", "sv", 1, when(TODAY), "tv")],
        ("movie", "3"): [listed("Arrival", "ar", 3, "2026-11-02T12:00:00Z"),
                         listed("Dune", "d1", 3, "2026-12-20T12:00:00Z")],
        ("game", "3"): [listed(f"Game {n}", f"g{n}", 3, f"2025-01-0{n}T12:00:00Z", "game")
                        for n in range(1, 6)],
    })  # fmt: skip
    assert [e["title"] for e in offered] == ["Severance", "Dune", "Arrival", "Game 5", "Game 4"]
    going, dune = offered[0], offered[1]
    assert going["subtitle"] == "Series · 2024 · In progress"
    assert [a["action"] for a in going["actions"]] == ["record"]  # what a word answer offers it
    assert going["place"]["params"]["media_id"] == "sv"
    assert dune["subtitle"].startswith("Film · 2024 · Watched") and not dune["actions"]
    assert shelf.posted() == []


async def test_opened_with_no_words_floppy_holding_nothing_or_down_offers_nothing(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, shelf: Shelf
) -> None:
    assert await lately(client, monkeypatch, shelf, {}) == []
    shelf.refuse = 500
    assert await lately(client, monkeypatch, shelf, {}) == []


# --- what the owner may do from the menu ---


async def test_plan_to_watch_plans_the_very_title_the_entry_named(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    note = await place(client)
    shelf.calls.clear()
    assert await wrote(client, "plan", note) == {
        "done": "Added Dune: Part Three (2026) to your Floppy list of what to watch",
        "planned": True,
    }
    assert shelf.posted() == [("/api/v1/media/movie/", {"source": "tmdb", "media_id": "d3",
                                                        "status": 0})]  # fmt: skip
    assert shelf.searched() == []  # the entry said which title: nothing is matched from words


async def test_mark_watched_records_it_today(client: httpx.AsyncClient, shelf: Shelf) -> None:
    answer = await wrote(client, "record", await place(client))
    assert {k: answer[k] for k in ("done", "recorded")} == {
        "done": "Marked Dune: Part Three (2026) as watched in Floppy", "recorded": True,
    }  # fmt: skip
    # PLG.64: the answer also says how to take it back, which that task's own tests cover.
    assert answer["undo"]["tool"] == "unrecord"
    (_, body), = shelf.posted()  # fmt: skip
    assert body == {"source": "tmdb", "media_id": "d3", "status": 3,
                    "end_date": TODAY.isoformat()}  # fmt: skip


async def test_a_press_that_names_no_title_does_nothing(client: httpx.AsyncClient) -> None:
    note = await place(client)
    refused = await client.post(
        f"/api/v1/plugins/{ID}/actions/record/writing",
        json={"object_id": note, "text": "@dune", "input": {"title": "Dune"}},
    )
    assert refused.status_code == 502  # the plugin refused it; nothing reached Floppy


async def test_autonomy_can_refuse_the_write_and_says_so(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    autonomy.set_tier(conn, CLASS, "never", Policy())
    note = await place(client)
    shelf.calls.clear()
    assert await wrote(client, "record", note) == {
        "done": "Didn't record Dune: Part Three in Floppy: Floppy record is turned off in Autonomy",
        "recorded": False,
    }
    assert shelf.posted() == []


# --- the card in a note ---


async def test_the_card_of_a_title_floppy_does_not_hold(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    drawn = card(conn, await place(client))
    assert drawn["title"]["text"] == "Dune: Part Three"
    assert drawn["about"]["text"] == "Film · 2026"
    assert drawn["holds"]["text"] == "Not in your Floppy"
    assert drawn["poster"]["url"] == "https://image.example/x.jpg"
    assert drawn["poster"]["variant"] == "poster"
    assert drawn["poster"]["fit"] == "contain"  # the whole poster, not a crop of its middle
    assert drawn["act_label"]["text"] == "Mark watched"
    assert drawn["act"]["variant"] == "primary"  # the one filled button
    assert drawn["open"]["variant"] == "borderless"  # the quiet link beside it
    assert drawn["open"]["address"] == BASE
    assert "action" not in drawn["open"]
    assert drawn["open_label"]["text"] == "Open in Floppy"


async def test_the_card_of_a_title_on_the_list(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    shelf.states = {"d3": state(consumption(0, start=when(date(TODAY.year, 12, 12))))}
    drawn = card(conn, await place(client))
    assert (drawn["sign"]["name"], drawn["sign"].get("tone")) == ("bookmark", None)
    assert drawn["holds"]["text"] == "On your list since 12 Dec"
    assert drawn["act_label"]["text"] == "Mark watched"


async def test_the_card_of_a_title_watched_and_rated(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    shelf.states = {"d3": state(consumption(3, end=when(TODAY), score=9.0))}
    drawn = card(conn, await place(client))
    assert (drawn["sign"]["name"], drawn["sign"]["tone"]) == ("check", "done")
    assert drawn["holds"]["text"] == "Watched today · **9 / 10**"
    assert drawn["act_label"]["text"] == "Change rating"
    assert "variant" not in drawn["act"]  # nothing is filled once it is done


async def test_a_game_card_is_marked_played(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    params = {"kind": "game", "source": "igdb", "media_id": "di", "title": "Dune: Imperium"}
    drawn = card(conn, await place(client, params))
    assert drawn["act_label"]["text"] == "Mark played"
    assert "poster" not in drawn  # Floppy gave no picture for it


# --- the card's own buttons ---


async def test_mark_watched_on_the_card_records_it_and_draws_the_card_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    note = await place(client)
    done = await press(client, "mark-done")
    assert done.status_code == 200, done.text
    assert done.json()["result"]["recorded"] is True
    assert shelf.posted()[0][1]["end_date"] == TODAY.isoformat()
    assert card(conn, note)["holds"]["text"] == "Watched today"  # drawn again from Floppy
    again = await press(client, "mark-done")  # pressed again: it is already watched, and says so
    assert again.json()["result"]["recorded"] is False
    assert len(shelf.posted()) == 1


async def test_change_rating_asks_for_a_number_and_the_number_reaches_floppy(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    shelf.states = {"d3": state(consumption(3, end=when(TODAY)))}
    note = await place(client)
    asked = await press(client, "change-rating")
    assert asked.status_code == 200, asked.text
    drawn = card(conn, note)
    assert drawn["rate_label"]["text"] == "Rate it"
    assert drawn["acts"]["component"] == "Column"  # its own line, so the 10 never wraps alone
    assert drawn["acts"]["children"] == ["rate_label", "rates"]
    assert drawn["rates"]["children"] == [f"r{n}" for n in range(1, 11)]
    assert [drawn[f"r{n}_label"]["text"] for n in range(1, 11)] == [str(n) for n in range(1, 11)]
    assert drawn["r9"]["action"]["event"] == {"name": "floppy.rate",
                                              "context": {"block": "b7", "rating": 9}}  # fmt: skip
    rated = await press(client, "rate", rating=9)
    assert rated.json()["result"]["recorded"] is True
    assert shelf.posted("PATCH")[-1][1] == {"score": 9}
    assert shelf.posted() == []  # a rating is not another viewing
    assert card(conn, note)["holds"]["text"] == "Watched today · **9 / 10**"


async def test_a_button_of_a_card_the_owner_took_out_does_nothing(
    client: httpx.AsyncClient, shelf: Shelf
) -> None:
    note = await place(client)
    emptied = await client.patch(f"{OBJECTS}/{note}", json={"blocks": {"version": 1, "blocks": []}})
    assert emptied.status_code == 200, emptied.text
    shelf.calls.clear()
    gone = await press(client, "mark-done")
    assert gone.status_code == 422  # the drawing went with the block: the core refuses the press
    ran = await client.post(  # and a press that reaches the plugin all the same changes nothing
        f"/api/v1/plugins/{ID}/run",
        json={"trigger": "action:mark-done", "input": {"block": "b7"}},
    )
    assert ran.json()["result"] == {"done": "That film card is no longer in the note"}
    assert shelf.calls == []


# --- staying live ---


async def test_the_cron_draws_every_placed_card_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    note = await place(client)
    assert card(conn, note)["holds"]["text"] == "Not in your Floppy"
    shelf.states = {"d3": state(consumption(3, end=when(TODAY), score=10.0))}  # changed in Floppy
    ran = await client.post(f"/api/v1/plugins/{ID}/run", json={"trigger": "cron:0"})
    assert ran.status_code == 200, ran.text
    assert card(conn, note)["holds"]["text"] == "Watched today · **10 / 10**"


async def test_the_tool_that_records_draws_the_placed_cards_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    note = await place(client)
    assert card(conn, note)["holds"]["text"] == "Not in your Floppy"
    asked = {"kind": "film", "title": "Dune: Part Three", "rating": 7, "date": TODAY.isoformat()}
    ran = await client.post(
        f"/api/v1/plugins/{ID}/run",
        json={"trigger": "tool:record", "input": asked},
    )
    assert ran.status_code == 200, ran.text
    assert card(conn, note)["holds"]["text"] == "Watched today · **7 / 10**"


async def test_the_undo_of_a_record_draws_the_placed_cards_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    note = await place(client)
    asked = {"kind": "film", "title": "Dune: Part Three", "rating": 7, "date": TODAY.isoformat()}
    ran = await client.post(f"/api/v1/plugins/{ID}/run",
                            json={"trigger": "tool:record", "input": asked})  # fmt: skip
    assert ran.status_code == 200, ran.text
    assert card(conn, note)["holds"]["text"] == "Watched today · **7 / 10**"

    back = ran.json()["result"]["undo"]
    taking = {"trigger": f"tool:{back['tool']}", "input": back["args"]}
    took = await client.post(f"/api/v1/plugins/{ID}/run", json=taking)
    assert took.status_code == 200, took.text
    assert card(conn, note)["holds"]["text"] == "Not in your Floppy"


async def test_the_handler_offers_nothing_without_an_address_and_token() -> None:
    """The guard itself, with no app around it: typing never reaches Floppy unset."""
    spec = importlib.util.spec_from_file_location("floppy_handler", PLUGINS / ID / "handler.py")
    assert spec is not None and spec.loader is not None
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)
    unset = SimpleNamespace(config={})
    assert handler.handle(unset, {"type": "mentions"}, {"q": "dune"}) == {"entries": []}


# --- the head of a note (PLG.70) ---


async def recorded_in_a_note(client: httpx.AsyncClient, params: dict[str, Any]) -> str:
    """``record`` run as a tool, then its card left in a note, as a capture run leaves it."""
    asked = {"kind": "film", "title": "Dune: Part Three", "date": TODAY.isoformat()}
    ran = await client.post(f"/api/v1/plugins/{ID}/run",
                            json={"trigger": "tool:record", "input": asked})  # fmt: skip
    assert ran.status_code == 200, ran.text
    return await place(client, params)


def head(conn: sqlite3.Connection, object_id: str) -> Any:
    found = surfaces.list_surfaces(conn, slot="object.head", target_object_id=object_id)
    return found[0] if found else None


async def test_a_title_with_its_picture_heads_the_note_it_was_recorded_from(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    note = await recorded_in_a_note(client, THREE)
    row = head(conn, note)
    assert (row.surface_id, row.producer) == (f"plugin:{ID}:object.head:{note}", f"plugin:{ID}")
    drawn = {c["id"]: c for c in row.a2ui_components}
    assert drawn["poster"]["url"] == THREE["image"] and drawn["holds"]["text"].startswith("Watched")

    await client.patch(f"{OBJECTS}/{note}", json={"blocks": {"version": 1, "blocks": []}})
    ran = await client.post(f"/api/v1/plugins/{ID}/run", json={"trigger": "cron:0"})
    assert ran.status_code == 200, ran.text
    assert head(conn, note) is None
    assert conn.execute("SELECT count(*) FROM plugin_records").fetchone()[0] == 0


async def test_a_title_without_a_picture_heads_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, shelf: Shelf
) -> None:
    bare = {k: v for k, v in result("Dune: Part Three", "d3", 2026).items() if k != "image"}
    shelf.search = envelope(bare)
    note = await recorded_in_a_note(client, {k: v for k, v in THREE.items() if k != "image"})
    assert card(conn, note)["holds"]["text"].startswith("Watched") and head(conn, note) is None
    assert conn.execute("SELECT count(*) FROM plugin_records").fetchone()[0] == 0
