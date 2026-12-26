"""llm-wiki, granted ``objects:write_blocks``, edits only the pages it made (PLG.10)."""

import json
import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest

from glueos.domain import objects
from glueos.mcp_tools import ToolError, call_tool, list_tools
from glueos.plugins import registry
from tests.test_plugin_object_edits import REFUSED, doc, edit

WIKI_MANIFEST = Path(__file__).resolve().parents[1] / "plugins" / "llm-wiki" / "plugin.json"


def test_llm_wiki_declares_the_capability_and_installs(conn: sqlite3.Connection) -> None:
    manifest = json.loads(WIKI_MANIFEST.read_text(encoding="utf-8"))
    assert "objects:write_blocks" in manifest["capabilities"]
    registry.install(conn, manifest)
    wiki = registry.scope(manifest)
    assert "update_object_blocks" in {t["name"] for t in list_tools(wiki)}
    page = cast(
        Any,
        call_tool(
            conn, wiki, "create_object", {"kind": "wiki.page", "title": "T", "blocks": doc("a")}
        ),
    )
    note = objects.create_object(conn, kind="note", blocks=doc("mine"))
    assert edit(conn, wiki, page["id"], "b")["blocks"] == doc("b")  # extends what it created
    with pytest.raises(ToolError, match=REFUSED):  # never the author's note
        edit(conn, wiki, note.id, "b")
    kept = objects.get_object(conn, note.id)
    assert kept is not None and kept.blocks == doc("mine")
    prompt = (WIKI_MANIFEST.parent / "prompt.md").read_text(encoding="utf-8")
    assert "update_object_blocks" in prompt and "never edit any other object" in prompt.lower()


def test_llm_wiki_prompt_tells_the_model_to_pass_and_retry_on_the_token() -> None:
    prompt = (WIKI_MANIFEST.parent / "prompt.md").read_text(encoding="utf-8")
    assert "`expected_updated_at`" in prompt and "re-read it with `get_object` once" in prompt
