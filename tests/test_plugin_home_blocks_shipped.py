"""weather-daily's and immich-daily-photo's home blocks, listed before their first run (PLG.24)."""

import shutil
from pathlib import Path

from tests.test_plugin_home_blocks import Client

EXAMPLES = Path(__file__).resolve().parents[1] / "plugins" / "examples"


async def test_the_bundled_plugins_list_their_blocks(make_client: Client, tmp_path: Path) -> None:
    for name in ("weather-daily", "immich-daily-photo"):
        shutil.copytree(EXAMPLES / name, tmp_path / "examples" / name)
    async with make_client(GLUEOS_PLUGINS_DIR=str(tmp_path)) as client:
        views = {v["id"]: v["home_blocks"] for v in (await client.get("/api/v1/plugins")).json()}
    assert views == {
        "immich-daily-photo": [
            {
                "surface_id": "plugin:immich-daily-photo:today",
                "title": "Photo of the day",
                "sizes": ["small", "medium", "wide", "bleed"],
                "default_size": "small",
                "chromes": ["bare", "card"],
                "default_chrome": "bare",
                "show": "always",
            }
        ],
        "weather-daily": [
            {
                "surface_id": "plugin:weather-daily:today",
                "title": "Today's weather",
                "sizes": ["orb", "pill", "small", "medium"],
                "default_size": "pill",
                "chromes": ["card", "bare"],
                "default_chrome": "card",
                "show": "relevant",
            }
        ],
    }
