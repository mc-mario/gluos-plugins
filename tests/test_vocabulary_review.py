"""PST.11 (mc-mario/gluos#3179): Vocabulario keeps its note by what it is, and makes it when there
is none.

The repo's real plugin, database, runtime and HTTP API: turning it on finds the note titled as
saved before (or «Vocabulario»), chooses it by its id with ``ctx.set_config``, or makes it with one
example card; a renamed note stays chosen, an archived one is never made again; the check counts
the cards and the lines of another shape, on the settings as typed."""

import copy
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos import validation
from glueos.domain import objects
from glueos.plugins import registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "vocabulary-review"
CRON = {"type": "cron", "expr": "0 6,18 * * *"}
SYNC = {"type": "action", "id": "sync"}
GLANCE = f"plugin:{ID}:glance"
SIDE = f"plugin:{ID}:screen:words:numbers"
TWO_FORMS = """# Animales

**Anverso:** el gato
**Reverso:** the cat

el perro || the dog
"""
GONE = "La nota de vocabulario está archivada o borrada: elige otra en Ajustes"


def manifest() -> dict[str, Any]:
    return json.loads((PLUGINS / ID / "plugin.json").read_text())


def before_the_update() -> dict[str, Any]:
    """0.5.0's manifest as far as the settings go: the note is a title, `Vocabulario` by default."""
    old = copy.deepcopy(manifest())
    old["version"], old["requires"] = "0.5.0", {"gluos": ">=1.0.0 <2.0.0"}
    old.pop("config_page")
    old["config_schema"]["properties"]["note"]["default"] = "Vocabulario"
    old["triggers"] = [t for t in old["triggers"] if t["type"] != "check"]
    old["capabilities"].remove("objects:create")
    return old


@pytest.fixture
async def app(
    make_client: Callable[..., Any], conn: sqlite3.Connection
) -> AsyncIterator[httpx.AsyncClient]:
    registry.install(conn, manifest())
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        yield client


def note(conn: sqlite3.Connection, title: str, text: str) -> str:
    doc = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    return objects.create_object(conn, kind="note", title=title, blocks=doc).id


async def turn_on(client: httpx.AsyncClient, config: dict[str, Any] | None = None) -> Any:
    body = {} if config is None else {"config": config}
    done = await client.post(f"/api/v1/plugins/{ID}/enable", json=body)
    assert done.status_code == 200, done.text
    return done.json()["check"]


async def check(client: httpx.AsyncClient, config: dict[str, Any] | None = None) -> Any:
    body = {} if config is None else {"config": config}  # none: the saved settings
    done = await client.post(f"/api/v1/plugins/{ID}/check", json=body)
    assert done.status_code == 200, done.text
    return done.json()


def run(conn: sqlite3.Connection, trigger: dict[str, Any]) -> Any:
    result, published = runtime.run_plugin(
        conn, ID, trigger, {}, plugins_dir=PLUGINS, policy=Policy()
    )
    runtime.announce(published)
    return result


def chosen(conn: sqlite3.Connection) -> Any:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    return (plugin.config or {}).get("note")


def titled(conn: sqlite3.Connection, title: str) -> list[tuple[str, str]]:
    found = conn.execute(
        "SELECT id, created_by FROM objects WHERE kind = 'note' AND title = ? ORDER BY id", (title,)
    ).fetchall()
    return [(row[0], row[1]) for row in found]


def fronts(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT json_extract(data, '$.front') FROM plugin_records"
        " WHERE plugin_id = ? AND collection = 'cards'",
        (ID,),
    ).fetchall()
    return sorted(front for (front,) in rows)


def words(conn: sqlite3.Connection, surface_id: str) -> list[str]:
    (doc,) = conn.execute(
        "SELECT json(a2ui_components) FROM surfaces WHERE surface_id = ?", (surface_id,)
    ).fetchone()
    return [c["text"] for c in json.loads(doc) if c.get("component") == "Text"]


def test_the_note_is_a_pick_in_its_group_with_no_title_by_default() -> None:
    m = manifest()
    assert m["version"] == "0.6.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    setting = m["config_schema"]["properties"]["note"]
    assert setting["type"] == "string" and "default" not in setting
    assert "required" not in m["config_schema"]
    assert m["config_page"]["settings"] == {"note": {"pick": "note"}}
    (group,) = m["config_page"]["groups"]
    assert (group["id"], group["title"], group["settings"]) == (
        "note",
        "Nota de vocabulario",
        ["note"],
    )
    assert "**Anverso:**" in group["description"] and "||" in group["description"]
    assert "objects:create" in m["capabilities"] and {"type": "check"} in m["triggers"]
    assert "objects:write_blocks" not in m["capabilities"]
    assert "No llama a ningún servicio" in m["description"]
    assert validation.validate_manifest(m) == []


async def test_turned_on_with_a_live_vocabulario_it_chooses_that_one_and_makes_none(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    vocab = note(conn, "Vocabulario", TWO_FORMS)
    said = await turn_on(app)
    assert chosen(conn) == vocab
    assert titled(conn, "Vocabulario") == [(vocab, "human")]
    assert fronts(conn) == ["el gato", "el perro"]  # both forms read
    assert said["ok"] and said["parts"][0]["id"] == "note"
    assert said["parts"][0]["says"] == "2 tarjetas"


async def test_a_title_saved_before_is_chosen_by_its_id_on_the_first_run_after_the_update(
    make_client: Callable[..., Any], conn: sqlite3.Connection
) -> None:
    registry.install(conn, before_the_update())
    registry.enable(conn, ID, {"note": "Palabras"})
    words_note = note(conn, "Palabras", "hola || hello")
    note(conn, "Vocabulario", "adiós || bye")  # the default title is not the one saved
    registry.install(conn, manifest())  # the update: the title stays saved, never refused
    assert chosen(conn) == "Palabras"
    assert run(conn, CRON)["synced"] is True
    assert chosen(conn) == words_note
    assert fronts(conn) == ["hola"]
    assert len(objects.list_objects(conn, kind="note")) == 2  # nothing made


async def test_a_title_saved_before_with_no_such_note_makes_vocabulario_when_turned_on(
    make_client: Callable[..., Any], conn: sqlite3.Connection
) -> None:
    registry.install(conn, before_the_update())
    registry.enable(conn, ID, {"note": "Palabras"})
    registry.install(conn, manifest())
    registry.disable(conn, ID)  # a new capability turns it off until the owner turns it on
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        await turn_on(client)
    ((made, by),) = titled(conn, "Vocabulario")
    assert by == f"plugin:{ID}" and chosen(conn) == made


async def test_with_no_note_it_makes_one_with_its_example_and_chooses_it_once(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    said = await turn_on(app)
    ((made, by),) = titled(conn, "Vocabulario")
    assert by == f"plugin:{ID}" and chosen(conn) == made
    text = [b["text"] for b in objects.get_object(conn, made).blocks["blocks"]]  # type: ignore[index]
    assert text[1] == "el gato || the cat" and "||" not in text[0] and "Vocabulario" in text[0]
    assert fronts(conn) == ["el gato"]
    assert said["ok"] and said["parts"][0]["says"] == "1 tarjeta"
    run(conn, CRON)
    await turn_on(app)  # on again: the chosen note is read, never made again
    assert [row[0] for row in titled(conn, "Vocabulario")] == [made]


async def test_a_note_renamed_after_being_chosen_is_still_read(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    vocab = note(conn, "Vocabulario", "hola || hello")
    await turn_on(app)
    objects.update_object(
        conn, vocab, actor="human", title="Palabras",
        blocks={"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": TWO_FORMS}]},
    )  # fmt: skip
    assert run(conn, CRON)["synced"] is True
    assert chosen(conn) == vocab and fronts(conn) == ["el gato", "el perro"]
    assert titled(conn, "Vocabulario") == []
    emptied = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": "nada aún"}]}
    objects.update_object(conn, vocab, actor="human", blocks=emptied)
    run(conn, SYNC)
    assert "Aún no hay tarjetas en la nota «Palabras»" in words(conn, GLANCE)


async def test_an_archived_note_is_never_made_again_and_the_check_says_so(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await turn_on(app)
    (made,) = [row[0] for row in titled(conn, "Vocabulario")]
    objects.update_object(conn, made, actor="human", archived=True)
    with pytest.raises(runtime.HandlerFailed, match=GONE):  # as 0.5.0 failed without its note
        run(conn, CRON)
    await turn_on(app)
    assert [row[0] for row in titled(conn, "Vocabulario")] == [made] and chosen(conn) == made
    assert fronts(conn) == ["el gato"]  # the cards kept stay to review
    assert GONE in words(conn, GLANCE) and GONE in words(conn, SIDE)
    said = await check(app)
    assert said["ok"] is False
    assert said["parts"] == [
        {"id": "note", "title": "Nota de vocabulario", "ok": False, "says": "La nota ya no está"}
    ]
    assert [(p["key"], p["message"]) for p in said["problems"]] == [
        ("note", "La nota elegida está archivada o borrada: elige otra.")
    ]


async def test_the_check_counts_cards_and_lines_of_another_shape_on_the_note_as_typed(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    odd = TWO_FORMS + "\nsolo || \n**Anverso:** huérfano\n# Otra\n**Reverso:** sin anverso\n"
    typed = note(conn, "Mis palabras", odd)
    said = await check(app, {"note": typed})  # picked, not saved
    assert said["ok"] is True
    assert said["parts"][0]["says"] == "2 tarjetas · 3 líneas con otra forma"
    assert chosen(conn) is None  # a check chooses nothing


async def test_the_check_without_a_note_or_without_cards_says_what_to_do(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    said = await check(app)
    assert said["ok"] is False and said["parts"][0]["says"] == "Sin nota"
    assert said["problems"] == [
        {"key": "note", "message": "Elige una nota o vuelve a activar el plugin para crearla"}
    ]
    assert titled(conn, "Vocabulario") == []  # a check makes nothing
    empty = note(conn, "Otra", "sin tarjetas aquí")
    said = await check(app, {"note": empty})
    assert said["ok"] is False and said["parts"][0]["says"] == "Ninguna tarjeta"
    (problem,) = said["problems"]
    assert problem["key"] == "note" and "«**Anverso:** hola»" in problem["message"]


async def test_of_two_notes_of_the_title_the_last_changed_is_taken_and_the_check_says_so(
    app: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    note(conn, "Vocabulario", "uno || one")
    newer = note(conn, "Vocabulario", "dos || two")
    said = await check(app)
    assert said["parts"][0]["says"] == (
        "1 tarjeta · hay 2 notas con este título: uso la última cambiada"
    )
    await turn_on(app)
    assert chosen(conn) == newer and fronts(conn) == ["dos"]
