"""PLG.70: plugins/examples/recipe-head fills the head of a note (slot ``object.head``) from what
the note says, keeps it true on each save, takes it down, and leaves another plugin's head alone.

The repo's real plugin, database and app; it reads nothing outside the note, so nothing is faked.
"""

import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos.domain import surfaces
from glueos.plugins import events
from tests.test_plugins import MakeClient

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, OBJECTS = "recipe-head", "/api/v1/objects"


@pytest.fixture
async def client(
    make_client: MakeClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    monkeypatch.setenv(events.DEBOUNCE_ENV, "0")
    async with make_client() as started:
        assert (await started.post(f"/api/v1/plugins/{ID}/enable")).status_code == 204
        yield started


def doc(*lines: str) -> dict[str, Any]:
    blocks = [{"id": f"p{i}", "type": "markdown", "text": t} for i, t in enumerate(lines)]
    return {"version": 1, "blocks": blocks}


def head(conn: sqlite3.Connection, object_id: str) -> Any:
    found = surfaces.list_surfaces(conn, slot="object.head", target_object_id=object_id)
    return found[0] if found else None


def words(row: Any) -> str:
    return next(c["text"] for c in row.a2ui_components if c["id"] == "about")


async def test_a_recipe_note_is_headed_kept_true_and_taken_down(
    client: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    body = {"kind": "note", "title": "Lentil soup", "blocks": doc("Serves 4, 45 min")}
    note = (await client.post(OBJECTS, json=body)).json()["id"]
    row = head(conn, note)
    assert (row.surface_id, row.producer) == (f"plugin:{ID}:object.head:{note}", f"plugin:{ID}")
    assert words(row) == "Serves 4 · 45 min"

    await client.patch(f"{OBJECTS}/{note}", json={"blocks": doc("Serves 6, 50 minutes")})
    assert words(head(conn, note)) == "Serves 6 · 50 min"

    await client.patch(f"{OBJECTS}/{note}", json={"blocks": doc("Serves 6")})
    assert head(conn, note) is None


async def test_a_note_another_plugin_heads_is_left_alone(
    client: httpx.AsyncClient, conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    note = (await client.post(OBJECTS, json={"kind": "note", "title": "Soup"})).json()["id"]
    theirs = [{"id": "root", "component": "Text", "text": "Someone else's"}]
    body = {"slot": "object.head", "components": theirs, "target_object_id": note}
    assert (await client.put(f"/api/v1/surfaces/core:object.head:{note}", json=body)).is_success
    with caplog.at_level("INFO", logger=f"glueos.plugins.{ID}"):
        await client.patch(f"{OBJECTS}/{note}", json={"blocks": doc("Serves 2, 20 min")})
    row = head(conn, note)
    assert (row.producer, row.a2ui_components) == ("core", theirs)
    assert "already has a head card from core" in caplog.text
