"""PLG.50: Keep on a row of a feed, in the owner's Karakeep or as a note.

The repo's real ``plugins/`` (feeds and Karakeep), database and runtime. The only fakes are the
outbound HTTP calls (``urllib.request.urlopen``): the feeds' sources and Karakeep's API, each
answering as its own tests have it. No model: the assistant's ports refuse if anything reaches
them.
"""

import json
import socket
import sqlite3
import urllib.request
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from pydantic import JsonValue

from glueos import agentic
from glueos.domain import autonomy
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.test_feeds_plugin_plg48 import (
    BLOG,
    CRON,
    HN,
    ID,
    NOW,
    PLUGINS,
    Network,
    card,
    records,
    runs,
)
from tests.test_karakeep_plugin import BASE, KEY, Karakeep, bookmark

KEEP: dict[str, JsonValue] = {"type": "action", "id": "keep"}
CARD: dict[str, Any] = {
    "card1_name": "Morning",
    "sources": [{"source": "hn"}, {"name": "The blog", "source": BLOG}],
}
STORY = "https://www.site0.example/post"  # the first row of the Hacker News tab


class Both:
    """``urlopen`` for the feeds' sources and for Karakeep, by address."""

    def __init__(self) -> None:
        self.feeds, self.karakeep = Network(), Karakeep()

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        if request.full_url.startswith(BASE):
            return self.karakeep.urlopen(request, timeout)
        return self.feeds(request, timeout)


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> Both:
    fake = Both()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("keeping a row never reaches a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    for found in registry.discover(PLUGINS):
        if found["id"] in (ID, "karakeep"):
            registry.install(conn, found)
    return conn


def karakeep_on(conn: sqlite3.Connection, tier: autonomy.Tier = "auto") -> None:
    registry.enable(conn, "karakeep", {"base_url": BASE + "/", "api_key": KEY})
    autonomy.set_tier(conn, "karakeep_write", tier, Policy())


def feeds_on(conn: sqlite3.Connection, **settings: Any) -> None:
    registry.enable(conn, ID, {**CARD, **settings})
    result, published = runtime.run_plugin(
        conn, ID, CRON, {}, plugins_dir=PLUGINS, policy=Policy(), at=NOW
    )
    runtime.announce(published)


def rows(conn: sqlite3.Connection, tab: int = 0) -> list[dict[str, Any]]:
    """The rows of one tab as the card has them, Keep included."""
    shown = card(conn)
    child = shown["root"]["tabs"][tab]["child"]
    return [r for i in shown[child]["children"] if "items" in shown[i] for r in shown[i]["items"]]


def press(conn: sqlite3.Connection, row: int = 0, tab: int = 0, **instead: Any) -> Any:
    """Press Keep on a row with what its button sends (or ``instead``)."""
    sent = instead or rows(conn, tab)[row]["action"]["action"]["event"]["context"]
    result, published = runtime.run_plugin(
        conn, ID, KEEP, dict(sent), plugins_dir=PLUGINS, policy=Policy(), at=NOW
    )
    runtime.announce(published)
    return result


def notes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    found = conn.execute(
        "SELECT id, title, created_by, json(blocks) AS blocks FROM objects ORDER BY created_at"
    )
    return [{**dict(r), "blocks": json.loads(r["blocks"])} for r in found]


def kept(conn: sqlite3.Connection) -> dict[str, Any]:
    return {k: v for k, v in records(conn).items() if k.startswith("kept-")}


def keep_runs(conn: sqlite3.Connection) -> list[tuple[str | None, str, str]]:
    """The runs of presses (a plugin's, sorted), after checking that no run anywhere was the
    assistant's: only deterministic runs (``det``), indexing a new note included."""
    found = runs(conn)
    assert {r.tier for r in found} == {"det"}
    return sorted((r.plugin_id, r.trigger or "", r.status) for r in found
                  if r.plugin_id and r.trigger != "cron")  # fmt: skip


@pytest.fixture
def feeds(installed: sqlite3.Connection, net: Both) -> Iterator[sqlite3.Connection]:
    yield installed


# --- what the card offers ---


def test_the_manifest_names_one_tool_and_every_row_sends_only_its_source_and_id(
    feeds: sqlite3.Connection,
) -> None:
    doc = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert [c for c in doc["capabilities"] if c.startswith("tools:")] == [
        "tools:karakeep.save_link"
    ]
    assert {"type": "action", "id": "keep", "command": False} in doc["triggers"]
    feeds_on(feeds)
    for tab in (0, 1):
        for row in rows(feeds, tab):
            event = row["action"]["action"]["event"]
            assert event["name"] == "feeds.keep" and row["action"]["label"] == "Keep"
            assert row["action"]["icon"] == "bookmark"  # what a phone draws for it
            assert sorted(event["context"]) == ["item", "source"]
            assert event["context"]["source"] == f"card1-source{tab + 1}"
            assert row["doneLabel"] == "In Karakeep" and "done" not in row  # the card's default
    feeds_on(feeds, card1_keep="Notes")
    assert {r["doneLabel"] for r in rows(feeds)} == {"Kept"}


# --- as a note: Karakeep off, or the card says Notes ---


def test_with_karakeep_off_keep_makes_a_note_without_the_assistant(
    feeds: sqlite3.Connection, net: Both
) -> None:
    feeds_on(feeds)
    assert press(feeds) == {"done": "Kept"}
    (note,) = notes(feeds)
    assert (note["title"], note["created_by"]) == ("Story 0", "plugin:feeds")
    blocks = [{k: v for k, v in b.items() if k != "id"} for b in note["blocks"]["blocks"]]
    assert blocks == [
        {"type": "link_card", "url": STORY},
        {"type": "markdown",
         "text": "From Hacker News · [Comments](https://news.ycombinator.com/item?id=1000)"},
    ]  # fmt: skip
    first = rows(feeds)[0]
    assert (first["done"], first["doneLabel"]) == (True, "Kept")
    assert [r.get("done") for r in rows(feeds)[1:]] == [None, None]
    (held,) = kept(feeds).values()
    assert (held["to"], held["address"], held["object_id"]) == ("note", STORY, note["id"])
    # one run of the feeds' button, ok, with no step for Karakeep (off): it runs and is sent nothing
    assert keep_runs(feeds) == [("feeds", "action:keep", "ok")]
    (pressed,) = [r for r in runs(feeds) if r.trigger == "action:keep"]
    assert [(s.text, s.ok) for s in pressed.steps] == [
        ("Looked through its records", True), ("Created a note", True),
        ("Saved a record", True), ("Updated its Home block", True),
    ]  # fmt: skip
    assert net.karakeep.calls == []


def test_a_card_set_to_notes_makes_a_note_even_with_karakeep_on(
    feeds: sqlite3.Connection, net: Both
) -> None:
    karakeep_on(feeds)
    feeds_on(feeds, card1_keep="Notes")
    assert press(feeds, row=1, tab=1) == {"done": "Kept"}
    (note,) = notes(feeds)
    assert note["title"] == "Post 1"
    assert note["blocks"]["blocks"][1]["text"] == (
        "From The blog · [Comments](https://example.com/c/1)"
    )
    assert net.karakeep.calls == [] and keep_runs(feeds) == [("feeds", "action:keep", "ok")]


def test_a_second_press_does_nothing_and_a_refresh_keeps_the_word(
    feeds: sqlite3.Connection, net: Both
) -> None:
    feeds_on(feeds)
    press(feeds)
    before = records(feeds)
    assert press(feeds) == {"done": "Kept"}
    assert len(notes(feeds)) == 1 and records(feeds) == before
    # the cron and the refresh button draw the card again: the row still says Kept
    feeds_on(feeds)
    runtime.run_plugin(
        feeds, ID, {"type": "action", "id": "refresh"}, {}, plugins_dir=PLUGINS, policy=Policy()
    )
    assert (rows(feeds)[0]["done"], rows(feeds)[0]["doneLabel"]) == (True, "Kept")


def test_a_kept_row_is_forgotten_a_month_after_it_left_every_feed(
    feeds: sqlite3.Connection, net: Both
) -> None:
    feeds_on(feeds)
    press(feeds)
    net.feeds.answers[HN] = json.dumps({"hits": []}).encode()  # the story left the front page
    for days, left in ((29, 1), (31, 0)):
        runtime.run_plugin(
            feeds, ID, CRON, {}, plugins_dir=PLUGINS, policy=Policy(), at=NOW + timedelta(days)
        )
        assert len(kept(feeds)) == left
    assert len(notes(feeds)) == 1  # the note itself stays: it is the owner's now


# --- in Karakeep ---


def test_with_karakeep_on_keep_sends_the_address_and_the_cards_tags_and_no_note(
    feeds: sqlite3.Connection, net: Both
) -> None:
    karakeep_on(feeds)
    feeds_on(feeds, card1_tags=" read later, news ,read later,, ")
    assert press(feeds) == {"done": "In Karakeep"}
    assert net.karakeep.asked() == ["POST /bookmarks", "POST /bookmarks/bm20/tags"]
    assert net.karakeep.sent() == [
        {"type": "link", "url": STORY, "source": "api"},  # no note
        {"tags": [{"tagName": "read later"}, {"tagName": "news"}]},
    ]
    assert notes(feeds) == []
    first = rows(feeds)[0]
    assert (first["done"], first["doneLabel"]) == (True, "In Karakeep")
    (held,) = kept(feeds).values()
    assert (held["to"], held["object_id"]) == ("karakeep", None)
    assert keep_runs(feeds) == [
        ("feeds", "action:keep", "ok"),
        ("karakeep", "tool:save_link:plugin:feeds", "ok"),  # Karakeep's own run, as PLG.52 has it
    ]
    assert press(feeds) == {"done": "In Karakeep"}  # a second press asks Karakeep nothing
    assert len(net.karakeep.calls) == 2


def test_already_in_karakeep_reads_the_same(feeds: sqlite3.Connection, net: Both) -> None:
    net.karakeep.held["bm01"] = bookmark(1, STORY)
    karakeep_on(feeds)
    feeds_on(feeds)
    assert press(feeds) == {"done": "In Karakeep"}
    assert list(net.karakeep.held) == ["bm01"] and rows(feeds)[0]["doneLabel"] == "In Karakeep"


@pytest.mark.parametrize(
    ("trouble", "words"),
    [
        ("down", "Karakeep could not be reached at the address in the settings"),
        ("refused", "Karakeep refused the API key in this connector's settings"),
        ("never", "Didn't save the link in Karakeep: Karakeep write is turned off in Autonomy"),
    ],
)
def test_karakeep_failing_says_could_not_keep_and_try_again_keeps_it_once(
    feeds: sqlite3.Connection, net: Both, trouble: str, words: str
) -> None:
    karakeep_on(feeds, "never" if trouble == "never" else "auto")
    feeds_on(feeds)
    net.karakeep.down = trouble == "down"
    net.karakeep.refuse = 401 if trouble == "refused" else None
    with pytest.raises(Exception, match="^Could not keep: ") as failed:
        press(feeds)
    assert getattr(type(failed.value), "for_owner", False) is True
    assert str(failed.value) == f"Could not keep: {words}"
    first = rows(feeds)[0]
    assert first["caption"] == "Could not keep" and first["failed"] is True
    assert first["action"]["label"] == "Try again"
    assert "done" not in first
    assert notes(feeds) == [] and net.karakeep.held == {}
    assert keep_runs(feeds) == [
        ("feeds", "action:keep", "error"),
        ("karakeep", "tool:save_link:plugin:feeds", "ok" if trouble == "never" else "error"),
    ]
    (error,) = feeds.execute(
        "SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)
    ).fetchone()
    assert error == f"{runtime.FOR_OWNER}Could not keep: {words}"
    # the word survives a refresh too
    feeds_on(feeds)
    assert rows(feeds)[0]["action"]["label"] == "Try again"
    # Karakeep back: Try again keeps it, once
    net.karakeep.down, net.karakeep.refuse = False, None
    autonomy.set_tier(feeds, "karakeep_write", "auto", Policy())
    assert press(feeds) == {"done": "In Karakeep"}
    assert press(feeds) == {"done": "In Karakeep"}
    assert len(net.karakeep.held) == 1 and notes(feeds) == []
    first = rows(feeds)[0]
    assert (first.get("caption"), first["done"]) == (None, True)


# --- what a press may name ---


@pytest.mark.parametrize(
    "sent",
    [
        {"source": "card1-source1", "item": "0" * 16},  # no such row
        {"source": "card1-source1", "item": "not-an-id"},
        {"source": "card9-source1", "item": "0" * 16},
        {"source": "card1-source1", "url": "https://evil.example/", "title": "Kept"},
    ],
)
def test_a_press_names_a_row_by_its_id_and_nothing_else(
    feeds: sqlite3.Connection, sent: dict[str, Any]
) -> None:
    feeds_on(feeds)
    with pytest.raises(Exception, match="row"):
        press(feeds, **sent)
    assert notes(feeds) == [] and kept(feeds) == {}


# --- over HTTP, as the home presses it ---


async def test_pressing_keep_on_the_home_answers_and_redraws_the_row(
    make_client: Any, net: Both, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("keeping a row never reaches a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        enabled = await client.post(f"/api/v1/plugins/{ID}/enable", json={"config": CARD})
        assert enabled.status_code == 204
        refresh = {"userAction": {"name": f"{ID}.refresh", "surfaceId": "core-glance",
                                  "context": {}}}  # fmt: skip
        assert (await client.post("/api/v1/actions", json=refresh)).status_code == 200

        async def shown() -> list[dict[str, Any]]:
            glance = (await client.get("/api/v1/surfaces?slot=glance")).json()
            (one,) = [s for s in glance if s["surface_id"] == "plugin:feeds:card-1"]
            parts = {c["id"]: c for c in one["a2ui_components"]}
            return parts["list0"]["items"]

        event = (await shown())[0]["action"]["action"]["event"]
        press = {"userAction": {**event, "surfaceId": "plugin:feeds:card-1",
                                "sourceComponentId": "list0"}}  # fmt: skip
        answer = await client.post("/api/v1/actions", json=press)
        assert answer.status_code == 200, answer.text
        assert answer.json()["result"] == {"done": "Kept"}
        assert (await shown())[0]["done"] is True
        (note,) = (await client.get("/api/v1/objects")).json()
        assert note["title"] == "Story 0"
