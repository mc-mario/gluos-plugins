"""Karakeep's gate when another plugin's handler calls its tool (PLG.52): set to never, it refuses
before any request."""
# ruff: noqa: F811 (the fixtures imported from the core's tests are the arguments of these)

import json
import sqlite3
from pathlib import Path

from glueos.domain import autonomy
from glueos.plugins import registry, runtime
from tests.conftest import enable_unchecked
from tests.test_call_tool_plg52 import KEEP, POLICY, URL, plugins, reader, runs, steps  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def test_karakeep_set_to_never_still_refuses_and_sends_nothing(
    conn: sqlite3.Connection, tmp_path: Path, plugins: Path
) -> None:
    manifest = json.loads((ROOT / "plugins" / "karakeep" / "plugin.json").read_text())
    registry.install(conn, manifest)
    # an address nothing listens on: had the gate let it through, the call would fail loudly
    enable_unchecked(conn, "karakeep", {"base_url": "http://127.0.0.1:9", "api_key": "k"})
    autonomy.set_tier(conn, "karakeep_write", "never", POLICY)
    registry.install(conn, reader("tools:karakeep.save_link"))
    dirs = registry.PluginDirs(plugins, ROOT / "plugins")
    result, _ = runtime.run_plugin(
        conn, "reader", KEEP, {"plugin": "karakeep", "args": {"url": URL, "tags": ["read"]}},
        plugins_dir=dirs, policy=POLICY,
    )  # fmt: skip
    assert isinstance(result, dict) and result["saved"] is False
    assert "turned off" in str(result["done"])
    called = next(r for r in runs(conn) if r.plugin_id == "karakeep")
    assert called.trigger == "tool:save_link:plugin:reader" and called.status == "ok"
    caller = next(r for r in runs(conn) if r.plugin_id == "reader")
    assert steps(caller) == [("Used Karakeep's Save link", True)]
