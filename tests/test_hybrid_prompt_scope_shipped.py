"""Every shipped plugin but daily-prompt keeps its prompt's scope whole and no schedule
``handler_only`` (COR.92)."""

from pathlib import Path
from typing import Any

import pytest

from glueos import validation
from glueos.plugins import registry

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"

NARROWED = "daily-prompt"  # the one that uses both (tests/test_daily_prompt.py)
DRAWS_LATER = "karakeep"  # redraws its card once the prompt stored the picks
BUNDLED = [m for m in registry.discover(PLUGINS) if m["id"] != NARROWED]


@pytest.mark.parametrize("bundled", BUNDLED, ids=[str(m["id"]) for m in BUNDLED])
def test_every_other_bundled_plugin_is_as_it_was(bundled: dict[str, Any]) -> None:
    assert validation.validate_manifest(bundled) == []
    assert "prompt_capabilities" not in bundled
    assert registry.prompt_scope(bundled) == registry.scope(bundled)
    schedules = [t for t in bundled["triggers"] if t["type"] in ("cron", "later")]
    assert not any("handler_only" in t for t in schedules) or bundled["id"] == DRAWS_LATER
