"""Each shipped plugin fits the core's plugin API and imports nothing of it (MKT.1)."""

import ast
import json
from pathlib import Path

import pytest

from glueos import plugins
from glueos.plugins import registry

ROOT = Path(__file__).resolve().parents[1]
BUNDLED = sorted((ROOT / "plugins").glob("*/plugin.json")) + sorted(
    (ROOT / "plugins" / "examples").glob("*/plugin.json")
)
CORE_PACKAGES = {"httpx", "websockets"}


def _imports(handler: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(handler.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.split(".")[0])
    return found


@pytest.mark.parametrize("manifest", BUNDLED, ids=lambda p: p.parent.name)
def test_a_bundled_plugin_imports_nothing_of_the_core_and_declares_what_it_needs(
    manifest: Path,
) -> None:
    declared = json.loads(manifest.read_text(encoding="utf-8")).get("requires", {})
    assert registry.fits(declared["gluos"], plugins.API)
    imported: set[str] = set()
    for handler in manifest.parent.rglob("*.py"):
        imported |= _imports(handler)
    assert "glueos" not in imported, "a handler gets the core through ctx (ctx.ToolError)"
    assert imported & CORE_PACKAGES <= set(declared.get("python", []))
