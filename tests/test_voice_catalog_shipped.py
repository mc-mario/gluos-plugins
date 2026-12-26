"""Every tool the voice lists passes through Gemini Live's cleaning of a schema (VOX.5)."""
# ruff: noqa: F811 (the fixtures imported from the core's tests are the arguments of these)

import sqlite3
from pathlib import Path
from typing import Any

from glueos.domain import voice_tools
from tests.test_gemini_live_vox4 import _handler
from tests.test_plugin_tools import plugin  # noqa: F401
from tests.test_voice_catalog_vox5 import _space

GEMINI_REFUSES = {"$ref", "$defs", "$schema", "additionalProperties", "const", "oneOf", "allOf"}


def _walk(schema: Any, path: str = "") -> list[str]:
    """Where a cleaned schema still holds what Gemini refuses, or a schema of no type."""
    if not isinstance(schema, dict):
        return [f"{path}: not a schema"]
    bad = [f"{path}/{k}" for k in schema if k in GEMINI_REFUSES]
    if not any(k in schema for k in ("type", "anyOf", "enum")):
        bad.append(f"{path}: no type")
    for name, sub in (schema.get("properties") or {}).items():
        bad += _walk(sub, f"{path}/properties/{name}")
    if "items" in schema:
        bad += _walk(schema["items"], f"{path}/items")
    for i, sub in enumerate(schema.get("anyOf") or []):
        bad += _walk(sub, f"{path}/anyOf/{i}")
    return bad


def test_every_listed_schema_passes_through_gemini_lives_cleaning(
    conn: sqlite3.Connection, plugin: Path
) -> None:
    listed = voice_tools.listed(conn, voice_tools.scope(_space(conn), "n1"))
    assert len(listed) > len(voice_tools.TOOLS)
    clean = _handler()._gemini_schema
    for tool in listed:
        assert _walk(clean(tool["parameters"]), tool["name"]) == []
    # a $ref is inlined from $defs, a recursive one ends as an object
    recursive = {
        "type": "object", "properties": {"a": {"$ref": "#/$defs/A"}},
        "$defs": {"A": {"type": "object", "properties": {"b": {"$ref": "#/$defs/A"}},
                        "additionalProperties": False}},
    }  # fmt: skip
    assert clean(recursive) == {"type": "object", "properties": {"a": {
        "type": "object", "properties": {"b": {"type": "object"}}}}}  # fmt: skip
    assert clean({"type": ["string", "null"], "const": "x"}) == {
        "type": "string", "nullable": True, "enum": ["x"],
    }  # fmt: skip
