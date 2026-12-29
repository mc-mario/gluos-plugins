"""PLG.43 (#704): Karakeep's curator, the proof of a plugin making interactive A2UI.

Sunday morning, or *Suggest something to read* from the bar, the handler picks the unread
bookmarks it may suggest and the owner's latest notes; the harness (faked: it calls the real Glue
tools as the model would) chooses some with a line of why, stores them and publishes the Home card.
Its Open as a note, Mark as read and Not interested buttons are ``handler_only`` actions: answered
at once, with no model run. Karakeep's HTTP is the fake of ``test_karakeep_plugin``.
"""

import asyncio
import json
import runpy
import sqlite3
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos import agentic, db
from glueos.domain import autonomy, surfaces
from glueos.harness import HarnessResult
from glueos.mcp_tools import Scope, call_tool
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.test_karakeep_plugin import BASE, CLASS, ID, KEY, PLUGINS, Karakeep, Setter, bookmark

ACTIONS = "/api/v1/actions"
SURFACE = "plugin:karakeep:glance"
SUGGEST = {"userAction": {"name": "karakeep.suggest-something-to-read",
                          "surfaceId": "core-glance", "context": {}}}  # from the bar  # fmt: skip


class Curator:
    """The model: reads the data it is given and stores and shows ``picks`` (id: why)."""

    name = "fake"

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.picks: dict[str, str] = {}
        self.data: list[dict[str, Any]] = []
        self.tools: list[list[str]] = []
        self.scope: Scope | None = None

    def port(self, scope: Scope) -> "Curator":
        self.scope = scope
        return self

    async def run_task(self, **kwargs: Any) -> HarnessResult:
        fenced = kwargs["prompt"].rsplit("```json\n", 1)[1].split("\n```", 1)[0]
        data = json.loads(fenced)["handler_result"]
        self.data.append(data)
        self.tools.append(sorted(kwargs["allowed_tools"]))
        shown = {b["id"]: b for b in data["bookmarks"]}
        assert self.scope is not None
        conn = db.connect(self.db_path)
        try:
            rows = []
            for bid, why in self.picks.items():
                pick = {"bookmark_id": bid, "title": shown[bid]["title"], "why": why,
                        "context": shown[bid]["context"], "url": shown[bid]["url"]}  # fmt: skip
                call_tool(conn, self.scope, "put_plugin_record",
                          {"collection": "suggested", "data": pick})  # fmt: skip
                rows.append({"title": pick["title"], "address": pick["url"],
                             "caption": f"{pick['context']} · {why}",
                             "actions": buttons(bid)})  # fmt: skip
            root = {"id": "root", "component": "Column", "children": ["picks"]}
            call_tool(conn, self.scope, "publish_surface", {"slot": "glance",
                      "surface_id": SURFACE, "components": [root,
                      {"id": "picks", "component": "List", "items": rows}]})  # fmt: skip
        finally:
            conn.close()
        return HarnessResult(ok=True, output={"suggested": len(self.picks)})


def buttons(bookmark_id: str) -> list[dict[str, Any]]:
    named = (
        ("Open as a note", "open"),
        ("Mark as read", "mark-read"),
        ("Not interested", "not-interested"),
    )
    return [
        {"label": label, "action": {"event": {"name": f"karakeep.{action}",
                                               "context": {"id": bookmark_id}}}}
        for label, action in named
    ]  # fmt: skip


@pytest.fixture
def curator(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Curator:
    fake = Curator(db_path)
    monkeypatch.setattr(agentic, "harness_port", fake.port)
    return fake


def card_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    row = surfaces.get_surface(conn, SURFACE)
    assert row is not None and isinstance(row.a2ui_components, list)
    parts = [c for c in row.a2ui_components if isinstance(c, dict)]
    rows: list[dict[str, Any]] = []
    for c in parts:
        items = c.get("items")
        if c["component"] == "List" and isinstance(items, list):
            rows += [i for i in items if isinstance(i, dict)]
    return rows


def titles(conn: sqlite3.Connection) -> list[str]:
    row = surfaces.get_surface(conn, SURFACE)
    assert row is not None and isinstance(row.a2ui_components, list)
    parts = [c for c in row.a2ui_components if isinstance(c, dict)]
    rows: list[str] = []
    for c in parts:
        items = c.get("items")
        if c["component"] == "List" and isinstance(items, list):
            rows += [str(i["title"]) for i in items if isinstance(i, dict)]
    # the closing line is one GlanceCard
    return rows or [str(c["title"]) for c in parts if c["component"] == "GlanceCard"]


def act(name: str, bookmark_id: str) -> dict[str, Any]:
    return {"userAction": {"name": f"karakeep.{name}", "surfaceId": SURFACE,
                           "sourceComponentId": "b0", "context": {"id": bookmark_id}}}  # fmt: skip


@pytest.fixture
def karakeep(monkeypatch: pytest.MonkeyPatch) -> Karakeep:
    fake = Karakeep()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


@pytest.fixture
def tier(conn: sqlite3.Connection, karakeep: Karakeep, monkeypatch: pytest.MonkeyPatch) -> Setter:
    """Karakeep installed and enabled from the repo's folder; sets its write class's tier."""
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE, "api_key": KEY})

    def set_tier(value: autonomy.Tier) -> None:
        autonomy.set_tier(conn, CLASS, value, Policy())

    set_tier("auto")
    return set_tier


@pytest.fixture
def shelf(karakeep: Karakeep) -> Karakeep:
    for n, url, title in (
        (1, "https://calm.example/ai-fatigue", "Coping with AI fatigue"),
        (2, "https://bread.example/sourdough", "Sourdough basics"),
        (3, "https://old.example/read", "Already read"),
        (4, "https://www.sea.example/tides", "How tides work"),
    ):
        karakeep.held[f"bm{n:02d}"] = bookmark(n, url, title, archived=n == 3)
    # read before, elsewhere: tagged "read" in Karakeep, still unarchived
    karakeep.held["bm05"] = bookmark(5, "https://done.example/x", "Read on the phone")
    karakeep.held["bm05"]["tags"] = [{"id": "t-read", "name": "Read", "attachedBy": "human"}]
    return karakeep


async def test_suggests_from_the_bar_and_each_button_answers_at_once(
    tier: Setter, shelf: Karakeep, curator: Curator, conn: sqlite3.Connection,
    client: httpx.AsyncClient,
) -> None:  # fmt: skip
    mine = await client.post("/api/v1/objects", json={"kind": "note", "title": "Drained by AI"})
    curator.picks = {"bm01": "You wrote about feeling drained by AI tools; this is about coping.",
                     "bm02": "You noted wanting to bake again."}  # fmt: skip

    started = await client.post(ACTIONS, json=SUGGEST)  # fmt: skip
    assert started.status_code == 202, started.text
    (data,) = curator.data
    # unread (not archived, not tagged read), newest first
    assert [b["id"] for b in data["bookmarks"]] == ["bm04", "bm02", "bm01"]
    assert data["bookmarks"][0]["context"] == "sea.example · saved 4 Dec"
    assert data["recent_notes"] == [{"id": mine.json()["id"], "title": "Drained by AI",
                                     "updated": mine.json()["updated_at"][:10]}]  # fmt: skip
    assert {"get_object", "search_objects", "put_plugin_record", "publish_surface"} <= set(
        curator.tools[0]
    )
    assert titles(conn) == ["Coping with AI fatigue", "Sourdough basics"]

    # Not interested: off the card, and never suggested again
    answer = await client.post(ACTIONS, json=act("not-interested", "bm02"))
    assert answer.status_code == 200, answer.text
    assert answer.json()["queued"] is False and titles(conn) == ["Coping with AI fatigue"]

    # The card the button redrew is Feeds' row (WEB.167): the title opens the bookmark, one quiet
    # line, the answers behind the row's "more" button
    (row,) = card_rows(conn)
    assert row["address"] == f"{BASE}/dashboard/preview/bm01" and "figures" not in row
    assert row["caption"].startswith(curator.picks["bm01"]) and row["caption"].count("\n") == 0
    assert [a["label"] for a in row["actions"]] == ["Open as a note", "Mark as read",
                                                     "Not interested"]  # fmt: skip

    # Open: a note with the link, made once
    opened = await client.post(ACTIONS, json=act("open", "bm01"))
    assert opened.status_code == 200, opened.text
    note_id = opened.json()["result"]["open"]
    note = (await client.get(f"/api/v1/objects/{note_id}")).json()
    assert note["title"] == "Coping with AI fatigue" and note["created_by"] == "plugin:karakeep"
    link, why = note["blocks"]["blocks"]
    assert (link["type"], link["url"]) == ("link_card", f"{BASE}/dashboard/preview/bm01")
    assert why["text"] == f"Suggested because: {curator.picks['bm01']}"
    # its card at the head of the details: the page, the way to Karakeep, one quiet line, and never
    # the title the note shows right above it
    head = surfaces.get_surface(conn, f"plugin:karakeep:object.head:{note_id}")
    assert head is not None and isinstance(head.a2ui_components, list)
    parts = {c["id"]: c for c in head.a2ui_components if isinstance(c, dict)}
    said = [c["text"] for c in parts.values() if c["component"] == "Text"]
    kept, page = f"{BASE}/dashboard/preview/bm01", "https://calm.example/ai-fatigue"
    assert said == [f"[calm.example]({page}) · [Karakeep]({kept})", "Saved 1 Dec 2026"]

    again = await client.post(ACTIONS, json=act("open", "bm01"))
    assert again.json()["result"] == {"open": note_id}

    # Mark as read: tagged read in Karakeep, left unarchived (a press is the owner's say-so, even
    # on "ask")
    tier("approved_only")
    read = await client.post(ACTIONS, json=act("mark-read", "bm01"))
    assert read.status_code == 200 and read.json()["result"]["done"] == "Tagged read in Karakeep"
    assert shelf.held["bm01"]["archived"] is False
    assert shelf.sent()[-1] == {"tags": [{"tagName": "read"}]}
    assert surfaces.get_surface(conn, SURFACE) is None  # nothing left: the card leaves Home
    assert len(curator.data) == 1  # no button ran the model

    # the next run: nothing read, dismissed or suggested in the last weeks comes back
    curator.picks = {"bm04": "You wrote about the sea."}
    assert (await client.post(ACTIONS, json=SUGGEST)).status_code == 202  # fmt: skip
    assert [b["id"] for b in curator.data[1]["bookmarks"]] == ["bm04"]
    assert titles(conn) == ["How tides work"]


async def test_the_sunday_run_and_an_empty_shelf(
    tier: Setter, shelf: Karakeep, curator: Curator, conn: sqlite3.Connection,
    client: httpx.AsyncClient, db_path: Path,
) -> None:  # fmt: skip
    manifest = json.loads((Path(__file__).parents[1] / "plugins" / ID / "plugin.json").read_text())
    cron, upkeep = [t for t in manifest["triggers"] if t["type"] == "cron"]
    assert cron == {"type": "cron", "expr": "0 9 * * 0"}  # Sunday 9:00, the owner may move it
    assert upkeep == {"type": "cron", "expr": "*/30 * * * *"}  # redraws the card, no model run
    curator.picks = {"bm01": "You wrote about AI tools."}

    def tick(trigger: dict[str, Any] = cron) -> None:  # what the per-minute cron task does
        own = db.connect(db_path)
        try:
            dirs = registry.plugin_dirs()
            runtime.dispatch(own, ID, trigger, {}, plugins_dir=dirs, policy=Policy())
        finally:
            own.close()

    # before any run there is no card: nothing was suggested yet
    await asyncio.to_thread(tick, upkeep)
    assert surfaces.get_surface(conn, SURFACE) is None and curator.data == []

    await asyncio.to_thread(tick)  # the model run is asyncio.run: never on the test's loop
    assert len(curator.data) == 1 and titles(conn) == ["Coping with AI fatigue"]

    # whatever the model drew, the upkeep draws the stored picks as Feeds' rows, with no model run
    conn.execute("UPDATE surfaces SET a2ui_components = jsonb(?) WHERE surface_id = ?",
                 (json.dumps([{"id": "root", "component": "Column", "children": ["b0"]},
                              {"id": "b0", "component": "GlanceCard", "title": "Old card"}]),
                  SURFACE))  # fmt: skip
    conn.commit()
    await asyncio.to_thread(tick, upkeep)
    (row,) = card_rows(conn)
    assert row["title"] == "Coping with AI fatigue"
    assert row["address"] == f"{BASE}/dashboard/preview/bm01"
    assert row["caption"] == "You wrote about AI tools. · calm.example · saved 1 Dec"
    assert len(curator.data) == 1

    # a denied write leaves Karakeep alone; a dismissed bookmark is still taken off
    tier("never")
    denied = await client.post(ACTIONS, json=act("mark-read", "bm01"))
    assert denied.json()["result"]["done"].startswith("Didn't mark it read")
    assert shelf.held["bm01"]["archived"] is False
    assert titles(conn) == ["Coping with AI fatigue"]

    # nothing unread left: the bar's press says so, and no model runs
    for found in shelf.held.values():
        found["archived"] = True
    asked = await client.post(ACTIONS, json=SUGGEST)  # fmt: skip
    assert asked.status_code == 200 and asked.json()["queued"] is False
    assert titles(conn) == ["Nothing unread in Karakeep to suggest"]
    assert len(curator.data) == 1


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Mistral 5 Nano and Flash | Hacker News", "Mistral 5 Nano and Flash"),
        ("GitHub - riozilla/hermes-proactive: A set of instructions", "riozilla/hermes-proactive"),
        ("Sphinx \u2014 outsource your thinking", "Sphinx \u2014 outsource your thinking"),
    ],
)
def test_a_row_names_the_page_without_what_its_site_adds(title: str, name: str) -> None:
    source = runpy.run_path(str(PLUGINS / ID / "handler.py"))
    (_, rows) = source["_card"]([{"bookmark_id": "bm01", "title": title, "why": "You asked."}])
    assert [r["title"] for r in rows["items"]] == [name]
