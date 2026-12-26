"""No shipped plugin is refused, nor found by ``glue_plugin_write``'s checks to show nothing
(CHK.3)."""

from pathlib import Path

import pytest

from glueos.harness import faults
from glueos.plugins import registry

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"


def bundled() -> list[Path]:
    return sorted(p.parent for p in PLUGINS.rglob("plugin.json"))


@pytest.mark.parametrize("folder", bundled(), ids=lambda p: p.name)
def test_no_bundled_plugin_is_refused_or_shows_nothing(folder: Path) -> None:
    found, problems = registry.check_folder(folder)
    assert problems == []
    said = faults.of_plugin(folder, found)
    assert {f.code for f in said} <= {faults.REQUIRED_SETTING}, said
