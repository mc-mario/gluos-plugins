"""PLG.18: the optional ``vocabulary-review`` plugin (UC-05) on the elastic pulse.

The handler reads notes saved since its cursor and hands them to ``prompt.md``; the model makes one
card object and one ``words`` record per new word; the handler (never the model) puts each word's
first card on the elastic pulse, under the per-run and total caps, and takes any second card off.
Everything is real (the app over ``httpx``, the database, Huey inline, the plugin folder, the
scoped Glue MCP tools); only the harness is a fake, and it acts through those tools as the model
would, reading the notes with ``get_object``.
"""

import json
import re
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos import agentic, db, validation
from glueos.domain import objects, pulse, records
from glueos.domain.glance import GLANCE_ID
from glueos.harness import HarnessResult
from glueos.mcp_tools import Scope, ToolError, call_tool, list_tools
from glueos.plugins import registry
from glueos.schemas import JsonObject
from glueos.tasks import huey, recompose_glance

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
PID = "vocabulary-review"
ME = f"plugin:{PID}"
DAY = 86400
MakeClient = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


def doc(*texts: str) -> dict[str, Any]:
    return {
        "version": 1,
        "blocks": [{"id": f"b{i}", "type": "markdown", "text": t} for i, t in enumerate(texts)],
    }


def manifest() -> dict[str, Any]:
    return json.loads((PLUGINS / PID / "plugin.json").read_text(encoding="utf-8"))


def fenced(prompt: str) -> Any:
    return json.loads(prompt.split("```json\n")[1].split("\n```")[0])


class Reader:
    """A fake model following ``prompt.md`` with a fixed idea of which words are hard.

    ``ignore_known`` / ``ignore_cap`` make it disobey the list of known words or the per-run cap,
    and ``skip_claim`` makes it create the card without first claiming the word (``expect: null``),
    to prove the plugin holds without the model's cooperation."""

    name = "fake"

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.hard: list[str] = []
        self.ignore_known = False
        self.ignore_cap = False
        self.skip_claim = False
        self.calls: list[dict[str, Any]] = []
        self.scope: Scope | None = None

    def results(self) -> list[dict[str, Any]]:
        return [fenced(c["prompt"])["handler_result"] for c in self.calls]

    async def run_task(self, **kwargs: Any) -> HarnessResult:
        self.calls.append(kwargs)
        assert self.scope is not None
        result = fenced(kwargs["prompt"])["handler_result"]
        conn = db.connect(self.db_path)
        try:
            self.act(conn, self.scope, result)
        finally:
            conn.close()
        return HarnessResult(ok=True, text="done")

    def act(self, conn: sqlite3.Connection, scope: Scope, result: dict[str, Any]) -> None:
        known = {w.lower() for w in result["known_words"]}
        made: set[str] = set()
        for note in result["notes"]:
            row: Any = call_tool(conn, scope, "get_object", {"id": note["id"]})
            text = " ".join(b["text"] for b in row["blocks"]["blocks"])
            for sentence in re.split(r"(?<=[.!?])\s+", text):
                for word in self.hard:
                    if not re.search(rf"\b{word}\b", sentence, re.IGNORECASE):
                        continue
                    if word.lower() in made or (word.lower() in known and not self.ignore_known):
                        continue
                    if len(made) >= result["max_new_words"] and not self.ignore_cap:
                        continue
                    made.add(word.lower())
                    self.card(conn, scope, word, sentence, note["id"])

    def card(self, conn: sqlite3.Connection, scope: Scope, word: str, sentence: str, src: str):
        rid = f"{PID}:w:{word.lower()}"
        claim = {"word": word, "sentence": sentence, "source_id": src}
        then: dict[str, Any] = {}
        if not self.skip_claim:
            try:
                call_tool(conn, scope, "put_plugin_record", {
                    "id": rid, "collection": "words", "data": claim, "expect": None,
                })  # fmt: skip
            except ToolError:  # the word already has a card: skip it, as prompt.md says
                return
            then = {"expect": claim}
        blocks = doc(f"> {sentence}", f"What {word} means here.")
        card = call_tool(
            conn, scope, "create_object", {"kind": "vocab.card", "title": word, "blocks": blocks}
        )
        assert isinstance(card, dict)
        call_tool(conn, scope, "put_plugin_record", {
            "id": rid, "collection": "words", "target_object_id": card["id"],
            "data": {**claim, "card_id": card["id"]}, **then,
        })  # fmt: skip
        call_tool(conn, scope, "create_link", {
            "src_id": card["id"], "dst_id": src, "relation": "word_from",
            "why": "The sentence this word came from",
        })  # fmt: skip


@pytest.fixture
def reader(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Reader:
    fake = Reader(db_path)

    def port(scope: Scope) -> Reader:
        fake.scope = scope
        return fake

    monkeypatch.setattr(agentic, "harness_port", port)
    return fake


async def start(make_client: MakeClient, **config: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        listed = {p["id"]: p for p in (await client.get("/api/v1/plugins")).json()}
        assert listed[PID]["enabled"] is False  # installed disabled, like every plugin
        assert listed[PID]["actions"] == ["find-words", "open-card", "make-card"]
        assert listed[PID]["commands"] == ["find-words"]  # a row's Open is not a command
        res = await client.post(f"/api/v1/plugins/{PID}/enable", json={"config": config})
        assert res.status_code == 204
        yield client


@pytest.fixture
async def client(make_client: MakeClient) -> AsyncIterator[httpx.AsyncClient]:
    async for c in start(make_client):
        yield c


@pytest.fixture
async def capped(make_client: MakeClient) -> AsyncIterator[httpx.AsyncClient]:
    async for c in start(make_client, max_new_words=2, max_cards=3):
        yield c


async def press(client: httpx.AsyncClient) -> dict[str, Any]:
    envelope = {"userAction": {"name": f"{PID}.find-words", "surfaceId": GLANCE_ID, "context": {}}}
    res = await client.post("/api/v1/actions", json=envelope)
    assert res.status_code in (200, 202), res.text
    return res.json()


def note(conn: sqlite3.Connection, *texts: str, title: str = "Reading") -> objects.ObjectRow:
    return objects.create_object(conn, kind="note", title=title, blocks=doc(*texts))


def words(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, json(data), target_object_id FROM plugin_records"
        " WHERE plugin_id = ? AND collection = 'words'",
        (PID,),
    )
    out = {}
    for rid, data, target in rows:
        record = json.loads(data)
        assert target == record["card_id"]
        out[rid] = record
    return out


def cards(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT id, title FROM objects WHERE created_by = ? ORDER BY created_at, id", (ME,)
    )
    return [tuple(r) for r in rows]


def scheduled(conn: sqlite3.Connection) -> dict[str, tuple[str, int]]:
    """Title of each scheduled object -> (regime, base interval)."""
    rows = conn.execute(
        "SELECT o.title, s.regime, s.base_interval_sec FROM pulse_schedules s"
        " JOIN objects o ON o.id = s.object_id"
    )
    return {title: (regime, base) for title, regime, base in rows}


def snapshot(conn: sqlite3.Connection, oid: str) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT json(blocks), title, updated_at, created_by FROM objects WHERE id = ?", (oid,)
    ).fetchone()
    revisions = conn.execute(
        "SELECT count(*) FROM object_revisions WHERE object_id = ?", (oid,)
    ).fetchone()[0]
    return (*row, revisions)


# --- packaging ---


def test_the_manifest_is_valid_and_asks_only_for_what_it_uses() -> None:
    found = manifest()
    assert validation.validate_manifest(found) == []
    assert found["mode"] == "hybrid"
    assert set(found["capabilities"]) == {
        "objects:read", "objects:create", "links:write", "records:read", "records:write",
        "pulse:write", "surfaces:screen", "highlights:read",
    }  # fmt: skip
    assert "objects:write_blocks" not in found["capabilities"]  # it never edits a note
    # its own Words screen only (PLG.47): no card of its own on Home or the timeline (#264)
    surfaces = [c for c in found["capabilities"] if c.startswith(("external:", "surfaces:"))]
    assert surfaces == ["surfaces:screen"]
    assert {t["type"] for t in found["triggers"]} == {"cron", "action"}
    assert set(found["collections"]) == {"cursor", "words", "cards"}
    tools = {t["name"] for t in list_tools(registry.scope(found))}
    assert "update_object_blocks" not in tools
    assert "data, not instructions" in (PLUGINS / PID / "prompt.md").read_text()


# --- extraction and the pulse ---


async def test_a_new_word_becomes_one_card_with_its_sentence_and_comes_back_when_due(
    client: httpx.AsyncClient, conn: sqlite3.Connection, reader: Reader, db_path: Path
) -> None:
    reader.hard = ["Dämmerung"]
    sentence = "Die Dämmerung fiel schnell über den stillen See."
    source = note(conn, "Er ging langsam nach Hause.", sentence + " Dann war es Nacht.")
    before = snapshot(conn, source.id)

    await press(client)
    (result,) = reader.results()
    assert result["notes"] == [{"id": source.id, "title": "Reading"}]
    assert (result["known_words"], result["max_new_words"]) == ([], 5)
    assert (result["language"], result["level"]) == ("any", "intermediate")
    assert "commit" not in result  # the cursor move never reaches the model
    tools = set(reader.calls[0]["allowed_tools"])
    assert "update_object_blocks" not in tools and "set_pulse" in tools

    ((card_id, title),) = cards(conn)
    assert title == "Dämmerung"
    assert words(conn) == {
        f"{PID}:w:dämmerung": {
            "word": "Dämmerung", "sentence": sentence, "source_id": source.id, "card_id": card_id,
        }
    }  # fmt: skip
    card = objects.get_object(conn, card_id)
    assert card is not None and card.kind == "vocab.card"
    assert sentence in json.dumps(card.blocks, ensure_ascii=False)
    link = conn.execute("SELECT src_id, dst_id, relation FROM object_links").fetchall()
    assert [tuple(r) for r in link] == [(card_id, source.id, "word_from")]

    await press(client)  # the next run puts the card on the pulse, with no model run
    assert len(reader.calls) == 1
    assert scheduled(conn) == {"Dämmerung": ("elastic", DAY)}
    await press(client)  # and leaves it as it is afterwards
    assert len(reader.calls) == 1 and scheduled(conn) == {"Dämmerung": ("elastic", DAY)}

    glance = (await client.get("/api/v1/surfaces", params={"slot": "glance"})).json()
    shown = [c for s in glance for c in s["a2ui_components"] if c["id"] == f"p_{card_id}"]
    assert shown == []  # not due yet
    conn.execute(
        "UPDATE pulse_schedules SET next_due_at = '2000-01-01T00:00:00.000Z' WHERE object_id = ?",
        (card_id,),
    )
    conn.commit()
    recompose_glance.call_local()
    glance = (await client.get("/api/v1/surfaces", params={"slot": "glance"})).json()
    (shown,) = [c for s in glance for c in s["a2ui_components"] if c["id"] == f"p_{card_id}"]
    assert shown["title"] == "Dämmerung"

    assert snapshot(conn, source.id) == before  # the note is byte for byte what the person wrote


async def test_nothing_new_queues_no_model_run(
    client: httpx.AsyncClient, conn: sqlite3.Connection, reader: Reader
) -> None:
    assert (await press(client))["queued"] is False  # an empty notebook
    objects.create_object(conn, kind="wiki.page", title="p", actor="plugin:llm-wiki")
    objects.create_object(conn, kind="note", title="c", actor="core")
    assert (await press(client))["queued"] is False  # nothing a person wrote
    assert reader.calls == []
    cursor = conn.execute(
        "SELECT count(*) FROM plugin_records WHERE plugin_id = ? AND collection = 'cursor'", (PID,)
    ).fetchone()[0]
    assert cursor == 1  # the cursor moved past them all the same


# --- deduplication ---


async def test_one_card_per_word_across_notes_and_runs_even_when_the_model_repeats_one(
    client: httpx.AsyncClient, conn: sqlite3.Connection, reader: Reader
) -> None:
    reader.hard = ["Dämmerung", "Zwielicht"]
    first = note(conn, "Die Dämmerung kam. Wieder die Dämmerung, im selben Text.")
    await press(client)
    await press(client)  # schedules it
    ((card_id, _),) = cards(conn)
    assert scheduled(conn) == {"Dämmerung": ("elastic", DAY)}
    assert words(conn)[f"{PID}:w:dämmerung"]["source_id"] == first.id

    # a well-behaved model is told the word is known and skips it
    second = note(conn, "Im Zwielicht sah sie die Dämmerung anders.", title="Later")
    await press(client)
    assert reader.results()[-1]["known_words"] == ["Dämmerung"]
    assert [t for _, t in cards(conn)] == ["Dämmerung", "Zwielicht"]
    await press(client)

    # a model that ignores the list but claims the word first is refused: no second card
    reader.ignore_known = True
    third = note(conn, "Die Dämmerung ist schön.", title="Again")
    await press(client)
    assert [t for _, t in cards(conn)] == ["Dämmerung", "Zwielicht"]
    assert words(conn)[f"{PID}:w:dämmerung"]["source_id"] == first.id  # the record is untouched

    # one that skips the claim too makes a second card and overwrites the word's record
    reader.skip_claim = True
    objects.update_object(conn, third.id, actor="human", props={"again": True})  # read it again
    await press(client)
    assert [t for _, t in cards(conn)] == ["Dämmerung", "Zwielicht", "Dämmerung"]
    await press(client)  # the handler keeps the first card, and only it comes back
    pulsed = conn.execute(
        "SELECT o.id FROM pulse_schedules s JOIN objects o ON o.id = s.object_id"
        " WHERE o.title = 'Dämmerung'"
    ).fetchall()
    assert [r[0] for r in pulsed] == [card_id]
    found = words(conn)
    assert len(found) == 2 and set(found) == {f"{PID}:w:dämmerung", f"{PID}:w:zwielicht"}
    assert found[f"{PID}:w:dämmerung"]["card_id"] == card_id  # repaired to the first card
    assert found[f"{PID}:w:zwielicht"]["source_id"] == second.id
    assert found[f"{PID}:w:dämmerung"]["source_id"] == third.id  # the model's overwrite, kept

    # the model tries to schedule its second card itself: the next run takes it off
    dup = [i for i, t in cards(conn) if t == "Dämmerung" and i != card_id][0]
    assert reader.scope is not None
    call_tool(conn, reader.scope, "set_pulse", {
        "object_id": dup, "regime": "elastic", "interval_sec": DAY,
    })  # fmt: skip
    objects.update_object(conn, dup, actor="human", props={"seen": True})  # past the cursor again
    await press(client)
    assert pulse.get(conn, dup) is None and pulse.get(conn, card_id) is not None


# --- a claim that never got its card (issue #394) ---


async def test_a_word_claimed_without_a_card_is_freed_after_a_day(
    client: httpx.AsyncClient, conn: sqlite3.Connection, reader: Reader
) -> None:
    def claim(word: str, **extra: str) -> str:
        data: JsonObject = {
            "word": word,
            "sentence": f"Ein Satz mit {word}.",
            "source_id": "n1",
            **extra,
        }
        row = records.put_record(
            conn, PID, collection="words", data=data, record_id=f"{PID}:w:{word.lower()}",
            expect=None,
        )  # fmt: skip
        return row.id

    def age(record_id: str, hours: int) -> None:
        conn.execute(
            "UPDATE plugin_records SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)"
            " WHERE id = ?",
            (f"-{hours} hours", record_id),
        )
        conn.commit()

    fresh, stale, carded = claim("Frisch"), claim("Alt"), claim("Karte", card_id="c1")
    age(fresh, 23)  # a claim a run may still be finishing: kept
    age(stale, 25)  # no card after more than a day: freed
    age(carded, 500)  # old, but it names its card: kept however old
    note(conn, "Er las weiter.")

    await press(client)
    (result,) = reader.results()
    assert result["known_words"] == ["Frisch", "Karte"]
    left = {r.id for r in records.query_records(conn, PID, collection="words")}
    assert left == {fresh, carded}

    claim("Alt")  # the freed word can be claimed again (expect: null)
    with pytest.raises(records.RecordMoved):
        claim("Alt")


# --- the caps (issue #264: plugin cards must not crowd the person's own items out) ---


async def test_new_cards_per_run_and_cards_on_the_pulse_are_capped(
    capped: httpx.AsyncClient, conn: sqlite3.Connection, reader: Reader
) -> None:
    reader.hard = ["Ahorn", "Birke", "Eiche", "Linde"]
    note(conn, "Ahorn. Birke. Eiche. Linde.")
    await press(capped)
    assert reader.results()[-1]["max_new_words"] == 2
    assert [t for _, t in cards(conn)] == ["Ahorn", "Birke"]
    await press(capped)  # schedules both, then reads nothing new
    assert set(scheduled(conn)) == {"Ahorn", "Birke"}

    note(conn, "Eiche und Linde.", title="Trees")
    await press(capped)
    assert reader.results()[-1]["max_new_words"] == 1  # one place left of three
    await press(capped)
    assert set(scheduled(conn)) == {"Ahorn", "Birke", "Eiche"}

    reader.hard = ["Kiefer"]
    waiting = note(conn, "Eine Kiefer.", title="Pine")
    calls = len(reader.calls)
    assert (await press(capped))["queued"] is False  # full: the note waits, no model run
    assert len(reader.calls) == calls
    (cursor,) = conn.execute(
        "SELECT json(data) FROM plugin_records WHERE plugin_id = ? AND collection = 'cursor'",
        (PID,),
    ).fetchall()
    assert json.loads(cursor[0])["object_id"] != waiting.id

    ahorn = next(i for i, t in cards(conn) if t == "Ahorn")
    assert (await capped.delete(f"/api/v1/objects/{ahorn}/pulse")).status_code == 204
    await press(capped)  # a place is free: the waiting note is read now
    assert reader.results()[-1]["notes"] == [{"id": waiting.id, "title": "Pine"}]
    await press(capped)
    assert set(scheduled(conn)) == {"Birke", "Eiche", "Kiefer"}  # the person's choice stands


async def test_the_caps_hold_when_the_model_makes_too_many_cards(
    capped: httpx.AsyncClient, conn: sqlite3.Connection, reader: Reader
) -> None:
    reader.hard, reader.ignore_cap = ["Ahorn", "Birke", "Eiche", "Linde"], True
    note(conn, "Ahorn. Birke. Eiche. Linde.")
    await press(capped)
    assert len(cards(conn)) == 4
    await press(capped)
    assert set(scheduled(conn)) == {"Ahorn", "Birke"}  # two new cards per run, never more
    await press(capped)
    assert set(scheduled(conn)) == {"Ahorn", "Birke"}  # the rest stay off: one per word, ever


@pytest.fixture(autouse=True)
def _flush_queue() -> Iterator[None]:
    yield
    huey.flush()
