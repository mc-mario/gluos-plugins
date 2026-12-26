"""The shipped plugins that come turned on, and each one's category (PLX.1)."""

import json
from pathlib import Path

from tests.test_preinstalled_plx1 import Client, listed, make_space, on

SHIPPED = Path(__file__).resolve().parents[1] / "plugins"


async def test_the_shipped_projects_and_weekly_review_come_turned_on(make_client: Client) -> None:
    async with make_client(GLUEOS_PLUGINS_DIR=str(SHIPPED)) as client:
        assert await on(client) == ["projects", "weekly-review"]
        assert await on(client, await make_space(client, "Work")) == ["projects", "weekly-review"]
        plugins = await listed(client)
    assert [i for i, p in plugins.items() if p["preinstalled"]] == ["projects", "weekly-review"]
    assert plugins["markdown-folder"]["example"] and not plugins["projects"]["example"]
    for path in [*SHIPPED.glob("*/plugin.json"), *SHIPPED.glob("examples/*/plugin.json")]:
        said = json.loads(path.read_text())
        assert plugins[said["id"]]["category"] == said["category"]
