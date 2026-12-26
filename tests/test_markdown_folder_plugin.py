"""FLW.7: plugins/examples/markdown-folder gives the assistant ``markdown_folder__write_note``.

The repo's real plugin, database, runtime and stdio MCP ``handle``, writing to a temporary folder.
"""

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from glueos.domain import autonomy, cmd
from glueos.mcp_tools import list_tools, stdio
from glueos.plugins import registry
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, TOOL, CLASS = "markdown-folder", "markdown_folder__write_note", "note_write"
Setter = Callable[[autonomy.Tier], None]


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    path = tmp_path / "vault"
    path.mkdir()
    return path


@pytest.fixture
def plugin(conn: sqlite3.Connection, vault: Path, monkeypatch: pytest.MonkeyPatch) -> Setter:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"folder": str(vault)})

    def tier(value: autonomy.Tier) -> None:
        autonomy.set_tier(conn, CLASS, value, Policy())

    tier("auto")
    return tier


def call(conn: sqlite3.Connection, **args: Any) -> tuple[bool, Any]:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": TOOL, "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return answer["result"]["isError"], (text if answer["result"]["isError"] else json.loads(text))


def files(vault: Path) -> dict[str, str]:
    return {str(p.relative_to(vault)): p.read_text() for p in vault.rglob("*") if p.is_file()}


def test_writes_a_new_note_then_adds_to_its_end(
    conn: sqlite3.Connection, plugin: Setter, vault: Path
) -> None:
    assert call(conn, path="Films/Blabla", text="# Blabla\n\nRated 5.") == (
        False,
        {"done": "Wrote Films/Blabla.md in your notes folder", "path": "Films/Blabla.md"},
    )
    assert call(conn, path="Films/Blabla.md", text="A longer review.\n\n") == (
        False,
        {"done": "Added to Films/Blabla.md in your notes folder", "path": "Films/Blabla.md"},
    )
    assert files(vault) == {"Films/Blabla.md": "# Blabla\n\nRated 5.\n\nA longer review.\n"}


def test_a_title_with_a_dot_still_becomes_a_markdown_note(
    conn: sqlite3.Connection, plugin: Setter, vault: Path
) -> None:
    assert call(conn, path="Dr. Strangelove", text="x")[1]["path"] == "Dr. Strangelove.md"


@pytest.mark.parametrize(
    "path", ["../outside.md", "/etc/passwd", "Films/../../x.md", ".obsidian/app.md", "C:/x.md"]
)
def test_refuses_any_place_outside_the_folder(
    conn: sqlite3.Connection, plugin: Setter, vault: Path, path: str
) -> None:
    error, answer = call(conn, path=path, text="x")
    assert not error and answer["path"] is None
    assert answer["done"].startswith("Didn't write")
    assert files(vault) == {} and not (vault.parent / "outside.md").exists()


def test_refuses_a_symlink_that_leads_out(
    conn: sqlite3.Connection, plugin: Setter, vault: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (vault / "Linked").symlink_to(outside, target_is_directory=True)
    answer = call(conn, path="Linked/x.md", text="x")[1]
    assert answer == {
        "done": "Didn't write Linked/x.md: it leads outside your notes folder",
        "path": None,
    }
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    ("tier", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
def test_writes_nothing_unless_the_gate_allows(
    conn: sqlite3.Connection, plugin: Setter, vault: Path, tier: autonomy.Tier, why: str
) -> None:
    plugin(tier)
    assert call(conn, path="Films/Blabla.md", text="x") == (
        False,
        {"done": f"Didn't write Films/Blabla.md: Note write {why} in Autonomy", "path": None},
    )
    assert files(vault) == {}


def test_a_folder_that_is_gone_is_a_tool_error(
    conn: sqlite3.Connection, plugin: Setter, vault: Path
) -> None:
    vault.rmdir()
    error, text = call(conn, path="x.md", text="x")
    assert error and "does not exist" in text
