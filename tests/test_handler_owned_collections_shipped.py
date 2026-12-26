"""The shipped hybrids' handler-owned collections (#216, #2194), on their real manifests."""

import json
import sqlite3
from pathlib import Path

import pytest

from glueos import validation
from glueos.domain import records
from glueos.mcp_tools import ToolError, call_tool
from glueos.plugins import registry

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"


def test_daily_prompts_given_is_not_the_models_to_move(conn: sqlite3.Connection) -> None:
    """The reproduction of #2194, on the shipped manifest."""
    manifest = json.loads((PLUGINS / "examples" / "daily-prompt" / "plugin.json").read_text())
    registry.install(conn, manifest)
    registry.enable(conn, "daily-prompt")
    given = records.put_record(
        conn, "daily-prompt", collection="given", data={"day": "2026-12-23", "notes": ["a"]},
        record_id="daily-prompt:given",
    )  # fmt: skip
    plugin = registry.get_plugin(conn, "daily-prompt")
    assert plugin is not None
    with pytest.raises(ToolError, match="'given' is written by the plugin's handler"):
        call_tool(conn, registry.prompt_scope(plugin), "put_plugin_record", {
            "collection": "prepared", "id": "daily-prompt:given",
            "data": {"question": "Q?", "note_id": "a", "part": "any", "day": "2026-12-23"},
        })  # fmt: skip
    assert records.query_records(conn, "daily-prompt", collection="given") == [given]


@pytest.mark.parametrize(
    ("plugin", "owned"),
    [
        ("foolscap-margin", {"cursor"}),
        ("llm-wiki", {"cursor"}),
        ("vocabulary-review", {"cursor", "cards"}),
    ],
)
def test_shipped_hybrids_flag_the_collections_only_their_handler_writes(
    plugin: str, owned: set[str]
) -> None:
    manifest = json.loads((PLUGINS / plugin / "plugin.json").read_text(encoding="utf-8"))
    assert validation.validate_manifest(manifest) == []
    flagged = {c for c in manifest["collections"] if records.handler_owned(manifest, c)}
    assert flagged == owned
