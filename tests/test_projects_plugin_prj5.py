"""PRJ.5: ``plugins/projects``, a project is a note and a capture finds its project.

The real plugin folder, a temporary database and the app, as ``docs/EXTENDING.md`` §7 does; no
model is called (what is asked of a note is PRJ.3's and RFX's own tests, here the options the
question would be asked are read from the list, as System 1 reads them). Covers *New project* from
the bar's words, the lists, the question's options following the Projects list (a new project, a
hand-tagged note, an archived one leaving), and the plugin holding nothing of its own.
"""

import json
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos.domain import reflex_questions
from glueos.validation import validate_manifest
from tests.test_plugin_rescan import rescan
from tests.test_plugin_rescan import write as write_plugin

MakeClient = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]
PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "projects"
OBJECTS = "/api/v1/objects"
TICK = {"kind": "tick"}


@pytest.fixture
def running(
    make_client: MakeClient, tmp_path: Path
) -> Callable[[], AbstractAsyncContextManager[Any]]:
    root = tmp_path / "plugins"
    root.mkdir()
    shutil.copytree(PLUGIN_DIR, root / "projects")
    return lambda: make_client(GLUEOS_PLUGINS_DIR=str(root))


async def on(client: httpx.AsyncClient) -> None:
    assert (await client.post("/api/v1/plugins/projects/enable")).status_code == 204


async def new_project(client: httpx.AsyncClient, context: Any) -> dict[str, Any]:
    """Press New project the way the Command Bar does: on the Glance, with the typed words."""
    name = "projects.new-project"
    action = {"userAction": {"name": name, "surfaceId": "core-glance", "context": context}}
    reply = await client.post("/api/v1/actions", json=action)
    assert reply.status_code == 200, reply.text
    opened = reply.json()["result"]["open"]
    return (await client.get(f"{OBJECTS}/{opened}")).json()


async def write(client: httpx.AsyncClient, text: str, title: str | None = None) -> str:
    """A note of the owner's, as the owner types it."""
    blocks = {"version": 1, "blocks": [{"id": "b0", "type": "markdown", "text": text}]}
    reply = await client.post(OBJECTS, json={"kind": "note", "title": title, "blocks": blocks})
    assert reply.status_code == 201, reply.text
    return reply.json()["id"]


async def set_field(client: httpx.AsyncClient, note_id: str, **values: Any) -> None:
    reply = await client.patch(f"{OBJECTS}/{note_id}/fields", json={"set": values})
    assert reply.status_code == 200, reply.text


async def my_lists(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    """The plugin's lists, by the id its manifest gives them."""
    found = (await client.get(OBJECTS, params={"kind": "list", "space": "all"})).json()
    return {o["props"]["list_of"]["id"]: o for o in found if "list_of" in (o["props"] or {})}


async def types(client: httpx.AsyncClient) -> dict[str, Any]:
    reply = await client.get("/api/v1/settings/fields.types")
    return reply.json() if reply.status_code == 200 else {}


async def labels(client: httpx.AsyncClient, list_id: str) -> list[str]:
    reply = await client.get(f"{OBJECTS}/{list_id}/rows")
    assert reply.status_code == 200, reply.text
    return [r["label"] for r in reply.json()["rows"]]


async def projects(client: httpx.AsyncClient) -> list[str]:
    return await labels(client, (await my_lists(client))["projects"]["id"])


def options(conn: sqlite3.Connection, skip: str | None = None) -> list[tuple[str, str | None]]:
    """What System 1 would be asked, as it reads it from the question the plugin made."""
    (found,) = [
        q
        for q in reflex_questions.list_questions(conn, _space(conn))
        if q.created_by.startswith("plugin:")
    ]
    return [(o.name, o.description) for o in reflex_questions.row_options(conn, found, skip=skip)]


def _space(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT id FROM spaces ORDER BY created_at, id LIMIT 1").fetchone()[0]


async def make_todo_list(client: httpx.AsyncClient) -> str:
    """The space's To do, which core makes once a note first holds ``Done``."""
    assert (await client.put("/api/v1/fields/Done", json=TICK)).status_code in (200, 201, 204)
    await set_field(client, await write(client, "Call the plumber"), Done=False)
    (todo,) = [
        o
        for o in (await client.get(OBJECTS, params={"kind": "list", "space": "all"})).json()
        if (o["props"] or {}).get("core_list") == "todo"
    ]
    return todo["id"]


def test_the_manifest_validates_and_declares_only_what_new_project_needs() -> None:
    manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text())
    validate_manifest(manifest)
    assert manifest["mode"] == "deterministic" and manifest["capabilities"] == ["objects:create"]
    assert "collections" not in manifest  # no table and no record of its own
    assert [f["name"] for f in manifest["fields"]] == ["Project", "Goes here"]
    assert [x["title"] for x in manifest["lists"]] == ["Projects", "Unsorted", "Project notes"]
    (ask,) = manifest["questions"]
    assert ask["name"] == "Which project is this for?"
    assert ask["options_from"] == {"list": "projects", "describe": "Goes here", "set": "Project"}


async def test_it_comes_turned_on_and_is_gone_once_the_owner_turns_it_off(
    running: Callable[[], Any],
) -> None:
    async with running() as client:
        (view,) = [p for p in (await client.get("/api/v1/plugins")).json() if p["id"] == "projects"]
        assert view["enabled"] is True
        assert (view["commands"], view["text_commands"]) == (["new-project"], ["new-project"])
        assert "Project" in await types(client)
        assert (await client.post("/api/v1/plugins/projects/disable")).status_code == 204
        assert await my_lists(client) == {}
        questions = (await client.get("/api/v1/reflex/questions")).json()
        assert not [q for q in questions if q["created_by"].startswith("plugin:")]
        name, context = "projects.new-project", {"text": "GlueOS"}
        action = {"userAction": {"name": name, "surfaceId": "core-glance", "context": context}}
        assert (await client.post("/api/v1/actions", json=action)).status_code == 404


async def test_new_project_makes_a_note_tagged_project_with_the_typed_words(
    running: Callable[[], Any],
) -> None:
    async with running() as client:
        await on(client)
        note = await new_project(client, {"text": "  GlueOS \n feedback "})
        assert note["created_by"] == "plugin:projects" and note["title"] == "GlueOS feedback"
        assert note["props"]["tags"] == ["project"]
        assert note["props"]["Goes here"] == ""  # there, to fill in
        assert "Project" not in note["props"]
        intro, notes = note["blocks"]["blocks"]
        assert intro["type"] == "markdown" and intro["text"] == ""  # the words are the owner's
        assert note["props"]["Tags"] == ["project"]
        made = await my_lists(client)
        assert notes == {
            "id": "notes",
            "type": "list_view",
            "listId": made["project-notes"]["id"],
            "withThisNote": True,
            "field": "Project",
        }  # fmt: skip  (no To do yet in this space: one list)
        assert await projects(client) == ["GlueOS feedback"]  # it is a project at once


async def test_new_project_places_the_spaces_to_do_before_the_notes_list(
    running: Callable[[], Any],
) -> None:
    async with running() as client:
        await on(client)
        todo = await make_todo_list(client)
        made = await my_lists(client)
        note = await new_project(client, {"text": "Garden"})
        _, first, second = note["blocks"]["blocks"]
        assert (first["listId"], second["listId"]) == (todo, made["project-notes"]["id"])
        assert all(b["withThisNote"] and b["field"] == "Project" for b in (first, second))
        # what points to it through Project shows in the notes list
        mine = await write(client, "Prune the roses")
        await set_field(client, mine, Project=note["id"])
        assert await labels(client, made["project-notes"]["id"]) == ["Prune the roses"]


@pytest.mark.parametrize(
    ("context", "title"),
    [
        ({}, "New project"),  # pressed from the command list with nothing typed
        ({"text": "   "}, "New project"),
        ({"text": 7}, "New project"),  # the press comes from the client: no name
        ({"text": "x" * 300}, "x" * 120),
    ],
)
async def test_the_name_is_the_typed_words_or_a_plain_default(
    running: Callable[[], Any], context: dict[str, Any], title: str
) -> None:
    async with running() as client:
        await on(client)
        assert (await new_project(client, context))["title"] == title


async def test_unsorted_is_what_the_owner_wrote_with_no_project_newest_first(
    running: Callable[[], Any],
) -> None:
    async with running() as client:
        await on(client)
        project = await new_project(client, {"text": "GlueOS"})
        await write(client, "An idea", title="Old idea")
        filed = await write(client, "A bug", title="A bug")
        await set_field(client, filed, Project=project["id"])
        await write(client, "Another", title="Newer idea")
        await write(client, "#project my own", title="Hand project")  # a project, not a capture
        unsorted = (await my_lists(client))["unsorted"]["id"]
        assert await labels(client, unsorted) == ["Newer idea", "Old idea"]


async def test_the_questions_options_follow_the_projects_list(
    running: Callable[[], Any], conn: sqlite3.Connection
) -> None:
    async with running() as client:
        await on(client)
        assert options(conn) == []  # no project yet: nothing to ask
        (asked,) = [
            q
            for q in (await client.get("/api/v1/reflex/questions")).json()
            if q["created_by"] == "plugin:projects"
        ]
        assert asked["about"] == "Finds which of your projects a note belongs to."
        glueos = await new_project(client, {"text": "GlueOS"})
        await set_field(client, glueos["id"], **{"Goes here": "feedback and ideas about GlueOS"})
        names = dict(options(conn))
        assert names["GlueOS"] == "feedback and ideas about GlueOS"
        assert "None of these" in names
        # a note the owner tags project by hand is a project too
        hand = await write(client, "#project Trip to Lisbon", title="Lisbon")
        assert {name for name, _ in options(conn)} == {"GlueOS", "Lisbon", "None of these"}
        # the note asked about is never one of its own options
        assert "Lisbon" not in dict(options(conn, skip=hand))


async def test_an_archived_project_leaves_the_options_and_what_pointed_to_it_keeps_its_field(
    running: Callable[[], Any], conn: sqlite3.Connection
) -> None:
    async with running() as client:
        await on(client)
        garden = await new_project(client, {"text": "Garden"})
        await new_project(client, {"text": "GlueOS"})
        roses = await write(client, "Prune the roses", title="Roses")
        await set_field(client, roses, Project=garden["id"])
        assert {n for n, _ in options(conn)} == {"Garden", "GlueOS", "None of these"}
        assert (
            await client.patch(f"{OBJECTS}/{garden['id']}", json={"archived": True})
        ).status_code == 200
        assert {n for n, _ in options(conn)} == {"GlueOS", "None of these"}
        assert await projects(client) == ["GlueOS"]
        kept = (await client.get(f"{OBJECTS}/{roses}")).json()
        assert kept["props"]["Project"] == garden["id"]  # it keeps its field


async def test_the_plugin_holds_no_record_of_its_own_and_off_leaves_the_fields(
    running: Callable[[], Any], conn: sqlite3.Connection
) -> None:
    async with running() as client:
        await on(client)
        project = await new_project(client, {"text": "GlueOS"})
        await set_field(client, project["id"], **{"Goes here": "feedback"})
        assert conn.execute("SELECT count(*) FROM plugin_records").fetchone()[0] == 0
        tiers = conn.execute("SELECT tier FROM runs WHERE plugin_id = 'projects'").fetchall()
        assert {t[0] for t in tiers} <= {"det"}  # no model was called
        assert (await client.post("/api/v1/plugins/projects/disable")).status_code == 204
        assert options_count(conn) == 0  # its question goes with it
        assert conn.execute("SELECT count(*) FROM plugin_records").fetchone()[0] == 0
        kept = (await client.get(f"{OBJECTS}/{project['id']}")).json()
        assert kept["props"]["Goes here"] == "feedback"  # the value stays
        assert (await types(client))["Project"]["kind"] == "note"


def options_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT count(*) FROM reflex_questions WHERE created_by = 'plugin:projects'"
    ).fetchone()[0]


async def test_a_rescan_keeps_it_as_it_is(running: Callable[[], Any]) -> None:
    async with running() as client:
        await rescan(client)
        await on(client)
        made = await my_lists(client)
        await rescan(client)
        assert {k: v["id"] for k, v in (await my_lists(client)).items()} == {
            k: v["id"] for k, v in made.items()
        }


# --- the two small mechanisms New project needed from the core (nothing about projects in them) ---

ECHO = """
def handle(ctx, trigger, payload):
    made = ctx.create_object("note", title="Echo", fields=payload.get("fields"))
    return {"text": payload.get("text"), "lists": ctx.lists(), "open": made["id"]}
"""


async def test_a_command_may_take_the_bars_words_and_a_note_is_born_with_fields(
    make_client: MakeClient, tmp_path: Path
) -> None:
    root = tmp_path / "plugins"
    triggers = [
        {"type": "action", "id": "say", "takes_text": True},
        {"type": "action", "id": "quiet", "takes_text": True, "command": False},
        {"type": "action", "id": "plain"},
    ]
    write_plugin(root / "echo", ECHO, triggers=triggers, capabilities=["objects:create"],
                 fields=[{"name": "Colour", "kind": "text"}])  # fmt: skip
    async with make_client(GLUEOS_PLUGINS_DIR=str(root)) as client:
        assert (await client.post("/api/v1/plugins/echo/enable")).status_code == 204
        (view,) = [p for p in (await client.get("/api/v1/plugins")).json() if p["id"] == "echo"]
        assert view["commands"] == ["say", "plain"]
        assert view["text_commands"] == ["say"]  # one the bar lists and that takes words

        async def press(context: dict[str, Any]) -> httpx.Response:
            body = {
                "userAction": {"name": "echo.say", "surfaceId": "core-glance", "context": context}
            }
            return await client.post("/api/v1/actions", json=body)

        done = await press({"text": "GlueOS", "fields": {"Colour": "green"}})
        assert done.status_code == 200, done.text
        result = done.json()["result"]
        assert result["text"] == "GlueOS" and result["lists"] == {"own": {}, "core": {}}
        made = (await client.get(f"{OBJECTS}/{result['open']}")).json()
        assert made["props"]["Colour"] == "green" and made["created_by"] == "plugin:echo"
        # a field that does not exist, or a value that does not fit, is refused: nothing is made
        before = len((await client.get(OBJECTS)).json())
        assert (await press({"fields": {"Nope": "x"}})).status_code == 502
        assert (await press({"fields": {"Colour": 3}})).status_code == 502
        assert len((await client.get(OBJECTS)).json()) == before
