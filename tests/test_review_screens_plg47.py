"""PLG.47: the weekly review's Week screen and vocabulary review's Words screen.

Each plugin's handler fills its screen section by section (``plugin:<id>:screen:<screen>:<section>``
in slot ``screen``) on its runs: the weekly review on its Sunday cron, *Write this week*, its
buttons and a refresh cron; vocabulary review on its crons and *Find new words*. A refresh cron
only fills the screen and never reaches the model; opening a screen runs nothing; a row's Open is a
``handler_only`` action that answers ``{"open": <id>}``, or ``{"open": "now", "node": <id>}`` for a
question about no note (WEB.188). Real plugin folders, real SQLite, Huey
inline; the harness is never called.
"""

import json
import runpy
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos import agentic, db
from glueos.domain import nodes, objects, pulse, questions
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from glueos.validation import validate_surface

Client = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]
PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
WEEK, VOCAB = "weekly-review", "vocabulary-review"
MADRID = ZoneInfo("Europe/Madrid")
AT = datetime(2026, 12, 9, 10, 0, tzinfo=MADRID)  # Wednesday of week 50 (7 to 13 December)
CHOICE = {"type": "choice", "options": [{"label": "Rye", "value": "rye"},
                                        {"label": "Spelt", "value": "spelt"}]}  # fmt: skip


def manifest(plugin_id: str) -> dict[str, Any]:
    return json.loads((PLUGINS / plugin_id / "plugin.json").read_text())


def refresh(plugin_id: str) -> dict[str, Any]:
    """The cron that only fills the screen (the second one each plugin declares)."""
    return [t for t in manifest(plugin_id)["triggers"] if t["type"] == "cron"][1]


def handle(conn: sqlite3.Connection, plugin_id: str, trigger: dict[str, Any], config=None) -> Any:
    ctx = runtime.PluginContext(
        conn, plugin_id, frozenset(manifest(plugin_id)["capabilities"]), config or {},
        Policy(timezone=MADRID), AT,
    )  # fmt: skip
    found = runpy.run_path(str(PLUGINS / plugin_id / "handler.py"))["handle"](ctx, trigger, {})
    return found, ctx


def sections(conn: sqlite3.Connection, plugin_id: str) -> dict[str, list[dict[str, Any]]]:
    """The plugin's screen surfaces by section, each checked against the catalog in slot screen."""
    out = {}
    rows = conn.execute(
        "SELECT surface_id, json(a2ui_components) FROM surfaces WHERE slot = 'screen'"
        " AND producer = ? ORDER BY surface_id",
        (f"plugin:{plugin_id}",),
    ).fetchall()
    for surface_id, raw in rows:
        components = json.loads(raw)
        assert validate_surface({"slot": "screen", "components": components}) == [], surface_id
        out[surface_id.rsplit(":", 1)[1]] = components
    return out


def parts(components: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in components}


def note(conn: sqlite3.Connection, made: datetime, text: str, actor: str = "human", **block) -> str:
    blocks = [{"type": "markdown", "text": text}] + ([block] if block else [])
    row = objects.create_object(
        conn, kind="note", blocks={"version": 1, "blocks": blocks}, actor=actor
    )
    stamp = made.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db.transaction(conn):
        conn.execute(
            "UPDATE objects SET created_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, row.id)
        )
    return row.id


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))

    def no_model(*_: Any, **__: Any) -> None:
        raise AssertionError("a screen is filled without a model")

    monkeypatch.setattr(agentic, "harness_port", no_model)
    for plugin_id in (WEEK, VOCAB):
        registry.install(conn, manifest(plugin_id))
        registry.enable(conn, plugin_id)
    return conn


def test_both_declare_a_screen_behind_its_capability() -> None:
    week, words = manifest(WEEK), manifest(VOCAB)
    assert "surfaces:screen" in week["capabilities"] and "surfaces:screen" in words["capabilities"]
    assert [(s["id"], s["label"], s["icon"]) for s in week["screens"]] == [
        ("week", "Week", "calendar")
    ]
    assert [(x["id"], x["column"]) for x in week["screens"][0]["sections"]] == [
        ("days", "main"), ("open", "main"), ("numbers", "side"), ("past", "side"),
    ]  # fmt: skip
    assert [(s["id"], s["label"], s["icon"]) for s in words["screens"]] == [
        ("words", "Words", "book")
    ]
    assert [(x["id"], x["column"]) for x in words["screens"][0]["sections"]] == [
        ("today", "main"), ("numbers", "side"),
    ]  # fmt: skip


def test_the_week_screen_counts_the_week_and_opens_what_is_open(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    monday = datetime(2026, 12, 7, 9, 0, tzinfo=MADRID)
    note(conn, monday, "Up early")
    note(conn, monday + timedelta(hours=3), "Bread with Ana")
    note(conn, monday + timedelta(days=1), "Walk", type="audio", id="a", attachmentId="att1")
    note(conn, AT - timedelta(hours=1), "", type="image", id="p", attachmentId="att2")
    old = note(conn, monday - timedelta(days=9), "Passport renewal")
    note(conn, monday - timedelta(days=2), "Walk on Saturday")  # last week's: the comparison
    pulse.put(conn, old, pulse.PulsePut(regime="once", due_at="2026-12-09T09:00:00"),
              AT - timedelta(days=1), MADRID)  # fmt: skip
    word = objects.create_object(conn, kind="vocab.card", title="atisbar", actor=f"plugin:{VOCAB}")
    pulse.put(
        conn,
        word.id,
        pulse.PulsePut(regime="once", due_at="2026-12-09T09:00:00"),
        AT - timedelta(days=1),
        MADRID,
    )  # due too: a plugin's card has its own place
    bread, _ = questions.ask(conn, actor="plugin:other", question="Which bread?",
                             form=questions.Choice.model_validate(CHOICE), policy=Policy(),
                             at=AT - timedelta(hours=2))  # fmt: skip
    fridge = note(conn, monday - timedelta(days=20), "Fix the fridge")
    handed = nodes.insert_node(conn, object_id=fridge, actor="human", at=AT, gate=False).node_id
    with db.transaction(conn):  # handed to the assistant, which asks while it works it
        conn.execute("UPDATE work_nodes SET status = 'delegated', handed_at = ? WHERE node_id = ?",
                     (AT.astimezone(UTC).isoformat(), handed))  # fmt: skip
    questions.ask(conn, actor=questions.ASSISTANT, question="Which shop?",
                  form=questions.Choice.model_validate(CHOICE), policy=Policy(),
                  at=AT - timedelta(minutes=90), work_node=handed)  # fmt: skip
    review = note(conn, datetime(2026, 12, 6, 18, 5, tzinfo=MADRID), "Week of 30 November",
                  actor=f"plugin:{WEEK}")  # fmt: skip
    gone = note(conn, datetime(2026, 11, 29, 18, 5, tzinfo=MADRID), "Week of 23 November",
                actor=f"plugin:{WEEK}")  # fmt: skip
    with db.transaction(conn):  # archived since
        conn.execute("UPDATE objects SET archived_at = updated_at WHERE id = ?", (gone,))
    _, ctx = handle(conn, WEEK, {"type": "action", "id": "skip-questions"})  # sets, fills
    ctx.put_record("weeks", {"week": "2026-W49", "note_id": review}, record_id="w49")
    ctx.put_record("weeks", {"week": "2026-W48", "note_id": gone}, record_id="w48")

    result, _ = handle(conn, WEEK, refresh(WEEK))
    assert result is None  # the refresh cron only fills the screen: no model run
    screen = sections(conn, WEEK)
    assert set(screen) == {"days", "open", "numbers", "past"}

    days = parts(screen["days"])
    chart = days["chart"]
    assert chart["title"] == "What you captured"
    assert chart["labels"] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    assert chart["series"] == [
        {"label": "Written", "values": [2, 0, 0, 0, 0, 0, 0]},
        {"label": "Voice", "values": [0, 1, 0, 0, 0, 0, 0]},
        {"label": "Photos", "values": [0, 0, 1, 0, 0, 0, 0]},
    ]
    assert chart["caption"] == "4 captures so far · most on Monday"
    assert days["write"]["action"] == {"event": {"name": f"{WEEK}.write-this-week"}}
    assert days["ask_label"]["text"] == "Ask me again next week"  # the owner skipped them
    assert days["about"]["text"].endswith("Your weekly reviews don't ask you questions.")

    rows = parts(screen["open"])["list"]["items"]
    assert [(r["title"], r["caption"]) for r in rows] == [
        ("Which bread?", "Waiting for your answer"),
        ("Which shop?", "Waiting for your answer"),
        ("Passport renewal", "Comes back today"),
    ]
    assert rows[0]["action"] == {"label": "Open", "action": {"event": {  # answered on Now
        "name": f"{WEEK}.open-note", "context": {"node": bread.node_id}}}}  # fmt: skip
    assert rows[1]["action"] == {"label": "Open", "action": {"event": {  # its note, as a due row
        "name": f"{WEEK}.open-note", "context": {"id": fridge}}}}  # fmt: skip
    assert rows[2]["action"]["action"] == {
        "event": {"name": f"{WEEK}.open-note", "context": {"id": old}}
    }

    numbers = parts(screen["numbers"])
    assert (numbers["captures"]["label"], numbers["captures"]["value"]) == ("Captures", "4")
    assert numbers["captures"]["caption"] == "Last week: 1"  # its comparison with itself
    assert numbers["answered"]["value"] == "0 of 2"

    past = parts(screen["past"])["list"]["items"]  # the archived review is left out
    assert past == [{"title": "Week 49", "caption": "30 November to 6 December",
                     "action": {"label": "Open", "action": {"event": {
                         "name": f"{WEEK}.open-note", "context": {"id": review}}}}}]  # fmt: skip


def test_an_empty_week_leaves_out_what_has_nothing(installed: sqlite3.Connection) -> None:
    result, _ = handle(installed, WEEK, refresh(WEEK))
    assert result is None
    screen = sections(installed, WEEK)
    assert parts(screen["days"])["chart"]["caption"] == "Nothing captured yet this week"
    days = parts(screen["days"])  # asking is on, but no question is on screen: no Skip
    assert days["acts"]["children"] == ["write"]
    assert days["about"]["text"] == (
        "Write this week makes a note of what you captured and what is still open. "
        "It may ask you a question or two about your week."
    )
    for empty in ("open", "past"):
        assert screen[empty] == [{"id": "root", "component": "Column", "children": []}]
    # no figure without its comparison: nothing this week or last leaves the numbers out
    assert screen["numbers"] == [{"id": "root", "component": "Column", "children": []}]


def test_skip_is_offered_only_beside_the_reviews_own_question(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    review = note(conn, AT - timedelta(hours=3), "Week of 7 December", actor=f"plugin:{WEEK}")
    _, ctx = handle(conn, WEEK, refresh(WEEK))
    ctx.put_record("weeks", {"week": "2026-W50", "note_id": review}, record_id="w50")
    questions.ask(conn, actor="plugin:other", question="Which bread?",
                  form=questions.Choice.model_validate(CHOICE), policy=Policy(),
                  at=AT - timedelta(hours=2))  # fmt: skip

    handle(conn, WEEK, refresh(WEEK))  # written, another's question only
    days = parts(sections(conn, WEEK)["days"])
    assert days["acts"]["children"] == ["write"] and "about" not in days

    questions.ask(conn, actor=f"plugin:{WEEK}", question="How did it feel?",
                  form=questions.Choice.model_validate(CHOICE), policy=Policy(),
                  at=AT - timedelta(hours=1))  # fmt: skip
    handle(conn, WEEK, refresh(WEEK))  # its own question waits, and is on screen
    screen = sections(conn, WEEK)
    assert parts(screen["days"])["ask_label"]["text"] == "Skip the questions"
    titles = [r["title"] for r in parts(screen["open"])["list"]["items"]]
    assert titles == ["How did it feel?", "Which bread?"]


def test_an_empty_words_screen_says_how_it_fills_and_what_comes_next(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    handle(conn, VOCAB, refresh(VOCAB))
    today = parts(sections(conn, VOCAB)["today"])
    assert today["about"]["text"].startswith("Words you may not know from your notes")
    assert today["list"]["text"] == "No words come back now."
    assert today["find_label"]["text"] == "Find new words"

    card = objects.create_object(conn, kind="vocab.card", title="atisbar",
                                 actor=f"plugin:{VOCAB}").id  # fmt: skip
    _, ctx = handle(conn, VOCAB, refresh(VOCAB))
    ctx.put_record("cards", {"word": "atisbar", "card_id": card}, target_object_id=card,
                   record_id="c0")  # fmt: skip
    for due, said in (
        ("2026-12-09T18:00:00", "later today"),
        ("2026-12-10T09:00:00", "tomorrow"),
        ("2026-12-12T09:00:00", "on Saturday"),
        ("2027-01-14T09:00:00", "on 14 January"),
    ):
        pulse.put(conn, card, pulse.PulsePut(regime="once", due_at=due), AT, MADRID)
        handle(conn, VOCAB, refresh(VOCAB))
        today = parts(sections(conn, VOCAB)["today"])
        assert today["list"]["text"] == f"The next one comes back {said}."

    handle(conn, VOCAB, refresh(VOCAB), {"max_cards": 1})  # full: a search adds nothing
    assert "find" not in parts(sections(conn, VOCAB)["today"])


def test_the_words_screen_lists_the_words_that_come_back(installed: sqlite3.Connection) -> None:
    conn = installed
    source = note(conn, AT - timedelta(days=3), "# Balcony plan\nDesde el balcón se atisba el mar.")
    cards = {}
    for n, word in enumerate(("atisbar", "sobremesa")):
        card = objects.create_object(conn, kind="vocab.card", title=word,
                                     actor=f"plugin:{VOCAB}").id  # fmt: skip
        cards[word] = card
        data = {"word": word, "sentence": "Desde el balcón se atisba el mar.",
                "source_id": source, "card_id": card}  # fmt: skip
        _, ctx = handle(conn, VOCAB, {"type": "cron", "expr": "0 6,18 * * *"})
        ctx.put_record("words", data, target_object_id=card, record_id=f"w{n}")
        ctx.put_record("cards", {"word": word, "card_id": card}, target_object_id=card,
                       record_id=f"c{n}")  # fmt: skip
    # The handler's clock is AT, while records are stamped by the database's clock: put them at AT
    # so the 8-week sparkline is deterministic whenever the test runs.
    stamp = AT.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db.transaction(conn):
        conn.execute("UPDATE plugin_records SET updated_at = ? WHERE plugin_id = ?", (stamp, VOCAB))
    due = pulse.PulsePut(regime="once", due_at="2026-12-09T09:30:00")
    pulse.put(conn, cards["atisbar"], due, AT - timedelta(days=1), MADRID)
    stranger = note(conn, AT - timedelta(days=2), "Not a word")
    pulse.put(conn, stranger, due, AT - timedelta(days=1), MADRID)  # due, but not a card

    result, _ = handle(conn, VOCAB, refresh(VOCAB), {"language": "Spanish", "level": "B2"})
    assert result is None
    screen = sections(conn, VOCAB)
    assert set(screen) == {"today", "numbers"}
    today = parts(screen["today"])
    assert today["list"]["title"] == "Today"
    assert today["list"]["items"] == [{
        "title": "atisbar",
        "caption": "“Desde el balcón se atisba el mar.” · Balcony plan",
        "action": {"label": "Open", "action": {"event": {
            "name": f"{VOCAB}.open-card", "context": {"id": cards["atisbar"]}}}},
    }]  # fmt: skip
    assert today["find"]["action"] == {"event": {"name": f"{VOCAB}.find-words"}}
    numbers = parts(screen["numbers"])
    assert "words" not in numbers  # a total that only grows is not shown
    assert (numbers["month"]["value"], numbers["month"]["caption"]) == ("2", "None last month")
    assert numbers["line"]["kind"] == "sparkline"
    assert numbers["line"]["series"][0]["values"] == [0, 0, 0, 0, 0, 0, 0, 2]

    pulse.unschedule(conn, cards["atisbar"])  # looked at: a regular run fills it again
    handle(conn, VOCAB, {"type": "cron", "expr": "0 6,18 * * *"})
    assert parts(sections(conn, VOCAB)["today"])["list"] == {
        "id": "list",
        "component": "Text",
        "variant": "caption",
        "text": "No words come back now.",
    }


@pytest.fixture
async def app(make_client: Client) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        yield client


async def test_opening_runs_nothing_and_the_menu_offers_both(
    app: httpx.AsyncClient, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_model(*_: Any, **__: Any) -> None:
        raise AssertionError("a screen is filled without a model")

    monkeypatch.setattr(agentic, "harness_port", no_model)
    for plugin_id in (WEEK, VOCAB):
        assert (await app.post(f"/api/v1/plugins/{plugin_id}/enable")).status_code == 204
    listed = {p["id"]: p for p in (await app.get("/api/v1/plugins")).json()}
    assert listed[WEEK]["screens"][0]["title"] == "Week"
    assert listed[VOCAB]["screens"][0]["title"] == "Words"
    menu = {"items": ["home", "notes", f"{WEEK}/week", f"{VOCAB}/words"]}
    reply = await app.put("/api/v1/settings/places.menu", json=menu)
    assert reply.status_code == 200 and reply.json() == menu

    conn = db.connect(db_path)
    try:
        runs = lambda: conn.execute("SELECT count(*) FROM runs").fetchone()[0]  # noqa: E731
        before = runs()
        assert (await app.get("/api/v1/surfaces", params={"slot": "screen"})).json() == []
        assert runs() == before  # opening a screen reads; it runs nothing

        for plugin_id in (WEEK, VOCAB):  # a refresh cron's Run now: the handler only
            ran = await app.post(f"/api/v1/plugins/{plugin_id}/run", json={"trigger": "cron:1"})
            assert ran.status_code == 200 and ran.json()["run"]["status"] == "ok", ran.text
        shown = (await app.get("/api/v1/surfaces", params={"slot": "screen"})).json()
        assert sorted(s["surface_id"] for s in shown) == [
            f"plugin:{VOCAB}:screen:words:numbers", f"plugin:{VOCAB}:screen:words:today",
            f"plugin:{WEEK}:screen:week:days", f"plugin:{WEEK}:screen:week:numbers",
            f"plugin:{WEEK}:screen:week:open", f"plugin:{WEEK}:screen:week:past",
        ]  # fmt: skip
        before = runs()
        (await app.get("/api/v1/surfaces", params={"slot": "screen"})).raise_for_status()
        assert runs() == before
    finally:
        conn.close()

    made = (await app.post("/api/v1/objects", json={"kind": "note", "title": "Boiler"})).json()
    for name, target in ((f"{WEEK}.open-note", made["id"]), (f"{VOCAB}.open-card", made["id"])):
        press = {"userAction": {"name": name, "surfaceId": "core-glance",
                                "context": {"id": target}}}  # fmt: skip
        reply = await app.post("/api/v1/actions", json=press)
        assert reply.status_code == 200 and reply.json()["result"] == {"open": target}
        press["userAction"]["context"] = {"id": "nope"}
        gone = (await app.post("/api/v1/actions", json=press)).json()["result"]
        assert "open" not in gone and gone["done"].endswith("no longer here")

    conn = db.connect(db_path)
    try:  # a question about no note, still waiting: Now on Home, with it in view
        asked, _ = questions.ask(conn, actor="plugin:other", question="Which bread?",
                                 form=questions.Choice.model_validate(CHOICE), policy=Policy(),
                                 at=datetime.now(UTC))  # fmt: skip
    finally:
        conn.close()
    press = {"userAction": {"name": f"{WEEK}.open-note", "surfaceId": "core-glance",
                            "context": {"node": asked.node_id}}}  # fmt: skip
    reply = await app.post("/api/v1/actions", json=press)
    assert reply.status_code == 200, reply.text
    assert reply.json()["result"] == {"open": "now", "node": asked.node_id}
    press["userAction"]["context"] = {"node": "nope"}
    gone = (await app.post("/api/v1/actions", json=press)).json()["result"]
    assert gone == {"done": "That question is no longer waiting"}
