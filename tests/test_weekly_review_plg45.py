"""PLG.45 (#706): the weekly review plugin, with an assisted retrospective about presence.

Its Sunday cron or *Write this week* runs the handler, which counts the week in the owner's time
zone and builds the note's card (a Chart of captures per day, what is still open, one button); the
harness (faked: it calls the real Glue tools as the model would) writes the note and asks two
questions on Home about the note, whose answers are added to it. A rerun the same week updates that
note; the card's button is a ``handler_only`` action, answered at once with no model run.
"""

import asyncio
import json
import runpy
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos import agentic, db
from glueos.domain import glance, note_card, objects, pulse, questions
from glueos.harness import HarnessResult
from glueos.mcp_tools import Scope, call_tool
from glueos.plugins import registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "weekly-review"
ACTIONS = "/api/v1/actions"
WRITE = {
    "userAction": {"name": f"{ID}.write-this-week", "surfaceId": "core-glance", "context": {}}
}  # from the bar
TOKYO = ZoneInfo("Asia/Tokyo")  # no DST; nine hours ahead of UTC, so local midnight is 15:00 UTC
FEEL = {
    "type": "choice",
    "options": [
        {"label": "Calm", "value": "calm"},
        {"label": "Full", "value": "full"},
        {"label": "Scattered", "value": "scattered"},
    ],
}
KEEP = "What would you keep from this week?"


class Reviewer:
    """The model: writes the note from the data it is given (or updates this week's) and asks."""

    name = "fake"

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.data: list[dict[str, Any]] = []
        self.tools: list[list[str]] = []
        self.prompts: list[str] = []
        self.scope: Scope | None = None

    def port(self, scope: Scope) -> "Reviewer":
        self.scope = scope
        return self

    async def run_task(self, **kwargs: Any) -> HarnessResult:
        self.prompts.append(kwargs["prompt"])
        fenced = kwargs["prompt"].rsplit("```json\n", 1)[1].split("\n```", 1)[0]
        data = json.loads(fenced)["handler_result"]
        self.data.append(data)
        self.tools.append(sorted(kwargs["allowed_tools"]))
        assert self.scope is not None
        lines = "; ".join(n["first_line"] for n in data["notes"]) or "nothing"
        summary = {"id": "summary", "type": "markdown", "text": f"You wrote: {lines}."}
        conn = db.connect(self.db_path)
        try:
            if "note" in data:
                mine = data["note"]
                blocks = [summary, data["card"], *mine["keep"]]
                call_tool(
                    conn,
                    self.scope,
                    "update_object_blocks",
                    {
                        "id": mine["id"],
                        "expected_updated_at": mine["updated_at"],
                        "blocks": {"version": 1, "blocks": blocks},
                    },
                )
                note_id = mine["id"]
            else:
                made = call_tool(
                    conn,
                    self.scope,
                    "create_object",
                    {
                        "kind": "note",
                        "title": data["title"],
                        "blocks": {"version": 1, "blocks": [summary, data["card"]]},
                    },
                )
                assert isinstance(made, dict)
                note_id = str(made["id"])
                call_tool(
                    conn,
                    self.scope,
                    "put_plugin_record",
                    {
                        "collection": "weeks",
                        "id": data["record_id"],
                        "data": {"week": data["week"], "note_id": note_id, "asked": data["ask"]},
                    },
                )
            asked = 0
            if data["ask"]:
                for question, form in (("How did this week feel?", FEEL), (KEEP, {"type": "text"})):
                    call_tool(
                        conn,
                        self.scope,
                        "ask_human",
                        {
                            "question": question,
                            "input": form,
                            "object_id": note_id,
                            "expires_in_hours": 48,
                        },
                    )
                    asked += 1
        finally:
            conn.close()
        return HarnessResult(ok=True, output={"note_id": note_id, "asked": asked})


@pytest.fixture
def reviewer(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Reviewer:
    fake = Reviewer(db_path)
    monkeypatch.setattr(agentic, "harness_port", fake.port)
    return fake


@pytest.fixture
def enabled(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    monkeypatch.setenv("GLUEOS_QUIET_HOURS", "00:00-00:00")  # the questions show at once
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID)
    return conn


def note(conn: sqlite3.Connection, made: datetime, text: str, **block: Any) -> str:
    """A note of the owner's, made (and last saved) at ``made``."""
    blocks = [{"type": "markdown", "text": text}] + ([block] if block else [])
    row = objects.create_object(
        conn, kind="note", blocks={"version": 1, "blocks": blocks}, actor="human"
    )
    stamp = made.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db.transaction(conn):
        conn.execute(
            "UPDATE objects SET created_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, row.id)
        )
    return row.id


def handler_ctx(conn: sqlite3.Connection, at: datetime, tz: ZoneInfo) -> runtime.PluginContext:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    return runtime.PluginContext(
        conn, ID, frozenset(manifest["capabilities"]), {}, Policy(timezone=tz), at
    )


def card_parts(block: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in block["components"]}


def test_the_week_is_counted_in_the_owners_time_zone(enabled: sqlite3.Connection) -> None:
    conn = enabled
    sunday = datetime(2026, 12, 13, 18, 0, tzinfo=TOKYO)  # the cron's time; Mon 7 to Sun 13
    monday = datetime(2026, 12, 7, 0, 0, tzinfo=TOKYO)
    note(conn, monday - timedelta(minutes=30), "Last Sunday, late")  # Sunday 6th: not this week
    note(conn, monday + timedelta(minutes=30), "Up early, *finally slept well*")  # Sun 15:30 UTC
    note(
        conn,
        monday + timedelta(days=2, hours=9),
        "Walk by the river",
        type="audio",
        id="a",
        attachmentId="att1",
    )
    note(conn, monday + timedelta(days=4, hours=20), "", type="image", id="p", attachmentId="att2")
    note(conn, sunday - timedelta(minutes=5), "# Dinner with Ana")
    plugin_note = objects.create_object(conn, kind="note", title="Not theirs", actor="plugin:x")
    old = note(conn, monday - timedelta(days=3), "Book list")
    due = pulse.PulsePut(regime="once", due_at="2026-12-13T19:00:00")
    pulse.put(conn, old, due, sunday - timedelta(days=2), TOKYO)
    form = questions.Choice.model_validate(FEEL)
    asked, _ = questions.ask(
        conn,
        actor="plugin:other",
        question="Which bread?",
        form=form,
        policy=Policy(),
        at=sunday - timedelta(hours=2),
    )
    questions.ask(
        conn,
        actor="plugin:other",
        question="Which film?",
        form=form,
        policy=Policy(),
        at=sunday - timedelta(days=3),
    )  # expired since

    handle = runpy.run_path(str(PLUGINS / ID / "handler.py"))["handle"]
    later = sunday + timedelta(hours=2)  # the reminder is due by now
    got = handle(handler_ctx(conn, later, TOKYO), {"type": "cron", "expr": "0 18 * * 0"}, {})

    assert (got["week"], got["title"], got["from"], got["to"]) == (
        "2026-W50",
        "Week of 7 December",
        "2026-12-07",
        "2026-12-13",
    )
    assert [(n["day"], n["first_line"]) for n in got["notes"]] == [
        ("Mon", "Up early, *finally slept well*"),
        ("Wed", "Walk by the river"),
        ("Fri", "A photo"),
        ("Sun", "Dinner with Ana"),
    ]
    assert plugin_note.id not in json.dumps(got) and got["captured"] == 4
    chart = card_parts(got["card"])["chart"]
    assert chart["labels"] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert chart["series"] == [
        {"label": "Written", "values": [1, 0, 0, 0, 0, 0, 1]},
        {"label": "Voice", "values": [0, 0, 1, 0, 0, 0, 0]},
        {"label": "Photos", "values": [0, 0, 0, 0, 1, 0, 0]},
    ]
    assert got["still_open"] == {
        "coming_back": [{"title": "Book list", "since": "2026-12-13"}],
        "waiting_questions": ["Which bread?"],
    }
    opens = lambda context: {"label": "Open", "action": {"event": {  # noqa: E731
        "name": f"{ID}.open-note", "context": context}}}  # fmt: skip
    assert card_parts(got["card"])["open"]["items"] == [
        {"title": "Book list", "caption": "Comes back today", "action": opens({"id": old})},
        {"title": "Which bread?", "caption": "Waiting for your answer",
         "action": opens({"node": asked.node_id})},  # about no note: Now, where it is answered
    ]  # fmt: skip
    assert note_card.problems(got["card"], conn=conn, writer=ID) == []  # a card it may store
    assert got["questions"] == {"answered": 0, "let_go": 1} and got["ask"] is True
    assert "note" not in got and asked.status == "proposed"

    # midweek, from the bar: only the days so far; a quiet scheduled week runs no model
    wednesday = monday + timedelta(days=2, hours=12)
    got = handle(
        handler_ctx(conn, wednesday, TOKYO), {"type": "action", "id": "write-this-week"}, {}
    )
    assert card_parts(got["card"])["chart"]["labels"] == ["Mon", "Tue", "Wed"]
    quiet = datetime(2027, 3, 14, 18, 0, tzinfo=TOKYO)
    assert handle(handler_ctx(conn, quiet, TOKYO), {"type": "cron", "expr": "0 18 * * 0"}, {})
    pulse.unschedule(conn, old)  # it was still coming back; now nothing is open at all
    assert (
        handle(handler_ctx(conn, quiet, TOKYO), {"type": "cron", "expr": "0 18 * * 0"}, {}) is None
    )


async def test_review_note_questions_answers_rerun_and_button(
    enabled: sqlite3.Connection, reviewer: Reviewer, client: httpx.AsyncClient
) -> None:
    conn = enabled
    await client.post(
        "/api/v1/objects",
        json={
            "kind": "note",
            "blocks": {
                "version": 1,
                "blocks": [{"type": "markdown", "text": "Sat in the sun with a coffee"}],
            },
        },
    )

    started = await client.post(ACTIONS, json=WRITE)
    assert started.status_code == 202, started.text
    (data,) = reviewer.data
    assert {
        "create_object",
        "update_object_blocks",
        "put_plugin_record",
        "ask_human",
        "get_object",
    } <= set(reviewer.tools[0])
    assert "never" in reviewer.prompts[0] and "Sat in the sun" in reviewer.prompts[0]
    weeks = "SELECT json(data) FROM plugin_records WHERE plugin_id = ?"
    (record,) = conn.execute(weeks, (ID,)).fetchall()
    note_id = json.loads(record[0])["note_id"]
    made = (await client.get(f"/api/v1/objects/{note_id}")).json()
    assert made["created_by"] == f"plugin:{ID}" and made["title"] == data["title"]
    summary, week = made["blocks"]["blocks"]
    assert summary["text"] == "You wrote: Sat in the sun with a coffee."
    parts = card_parts(week)
    assert parts["chart"]["component"] == "Chart" and parts["ask_label"]["text"] == (
        "Skip the questions"
    )
    assert parts["ask"]["action"] == {"event": {"name": f"{ID}.skip-questions"}}

    # the two questions are on Home, about the review note
    shown = glance.compose(conn, datetime.now(UTC))
    asks = {c["id"]: c for c in shown}
    abouts = [c["text"] for c in shown if c["id"].endswith("_about")]
    assert abouts == [f"About: {data['title']}"] * 2
    cards = [c for c in shown if c["component"] == "WorkNodeCard"]
    assert [c["evidence"] for c in cards] == [[{"objectId": note_id, "title": data["title"]}]] * 2
    # WEB.147: who asks leads the card, with the plugin's icon (its first screen's)
    assert [(c["title"], c.get("icon")) for c in cards] == [("Weekly review asks", "calendar")] * 2
    feel, keep = sorted((c["workNodeId"] for c in cards), key=lambda n: asks[f"n_{n}_q"]["text"])

    # the answers join the note, under their questions, as the owner's
    for node_id, value in ((feel, "calm"), (keep, "The mornings outside")):
        press = {
            "userAction": {
                "name": "answer",
                "surfaceId": glance.GLANCE_ID,
                "context": {"workNodeId": node_id, "value": value},
            }
        }
        assert (await client.post(ACTIONS, json=press)).status_code == 200
    after = (await client.get(f"/api/v1/objects/{note_id}")).json()
    texts = [b.get("text") for b in after["blocks"]["blocks"]]
    assert texts[2:] == [
        "**How did this week feel?**\n\nCalm",
        f"**{KEEP}**\n\nThe mornings outside",
    ]
    newest = (
        "SELECT actor FROM object_revisions WHERE object_id = ?"
        " ORDER BY created_at DESC, rev_id DESC LIMIT 1"
    )
    (actor,) = conn.execute(newest, (note_id,)).fetchone()
    assert actor == "human"

    # a rerun the same week updates that note, keeps the answers and does not ask again
    await client.post("/api/v1/objects", json={"kind": "note", "title": "Long call with Dad"})
    assert (await client.post(ACTIONS, json=WRITE)).status_code == 202
    assert reviewer.data[1]["note"]["id"] == note_id and reviewer.data[1]["ask"] is False
    assert (
        conn.execute(
            "SELECT count(*) FROM objects WHERE created_by = ?", (f"plugin:{ID}",)
        ).fetchone()[0]
        == 1
    )
    again = (await client.get(f"/api/v1/objects/{note_id}")).json()
    texts = [b.get("text") for b in again["blocks"]["blocks"]]
    assert "Long call with Dad" in texts[0] and texts[2:] == [
        "**How did this week feel?**\n\nCalm",
        f"**{KEEP}**\n\nThe mornings outside",
    ]
    asked_now = questions.asked_since(
        conn, datetime.now(UTC) - timedelta(days=1), datetime.now(UTC)
    )
    assert [q["status"] for q in asked_now] == ["answered", "answered"]

    # the button: answered at once, no model run; the next review asks no questions
    press = {
        "userAction": {
            "name": f"{ID}.skip-questions",
            "context": {"objectId": note_id, "blockId": "week"},
        }
    }
    pressed = await client.post(ACTIONS, json=press)
    assert pressed.status_code == 200, pressed.text
    assert pressed.json()["queued"] is False and len(reviewer.data) == 2
    assert pressed.json()["result"]["done"].startswith("Your weekly reviews won't ask")
    assert (await client.post(ACTIONS, json=WRITE)).status_code == 202
    off = card_parts(reviewer.data[2]["card"])
    assert off["ask_label"]["text"] == "Ask me again next week" and reviewer.data[2]["ask"] is False
    assert off["ask"]["action"] == {"event": {"name": f"{ID}.ask-again"}}


async def test_the_sunday_run_and_a_question_only_about_its_own_note(
    enabled: sqlite3.Connection, reviewer: Reviewer, client: httpx.AsyncClient, db_path: Path
) -> None:
    conn = enabled
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    cron = next(t for t in manifest["triggers"] if t["type"] == "cron")
    assert cron == {"type": "cron", "expr": "0 18 * * 0"}  # Sunday 18:00, the owner may move it
    await client.post("/api/v1/objects", json={"kind": "note", "title": "Swam in the sea"})

    def tick() -> None:  # what the per-minute cron task does when the expression is due
        own = db.connect(db_path)
        try:
            runtime.dispatch(
                own,
                ID,
                cron,
                {},
                plugins_dir=registry.plugin_dirs(),
                policy=Policy(quiet_start=datetime.min.time(), quiet_end=datetime.min.time()),
            )
        finally:
            own.close()

    await asyncio.to_thread(tick)  # the model run is asyncio.run: never on the test's loop
    assert (
        len(reviewer.data) == 1 and reviewer.data[0]["notes"][0]["first_line"] == "Swam in the sea"
    )

    # a plugin asks only about a note it made; the assistant never names one
    theirs = (await client.post("/api/v1/objects", json={"kind": "note", "title": "Mine"})).json()
    assert reviewer.scope is not None
    with pytest.raises(Exception, match="note you made"):
        call_tool(
            conn,
            reviewer.scope,
            "ask_human",
            {"question": "How was it?", "input": {"type": "text"}, "object_id": theirs["id"]},
        )
    with pytest.raises(Exception, match="only for a plugin"):
        assistant = Scope(conversation="x", capabilities=frozenset({"nodes:propose"}))
        call_tool(
            conn,
            assistant,
            "ask_human",
            {"question": "How was it?", "input": {"type": "text"}, "object_id": theirs["id"]},
        )
