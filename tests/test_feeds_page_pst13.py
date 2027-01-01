"""PST.13: Feeds' settings page puts its three Reddit settings in one group whose description holds
the steps, the card's settings in a group before it; the core takes the page as declared."""

import json
from pathlib import Path

from glueos import validation
from glueos.plugins import page

MANIFEST = Path(__file__).resolve().parents[1] / "plugins/feeds/plugin.json"


def test_the_page_has_a_card_group_then_the_reddit_group_the_core_takes() -> None:
    m = json.loads(MANIFEST.read_text())
    assert m["version"] == "0.4.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    assert not any(t["type"] == "check" for t in m["triggers"])
    groups = m["config_page"]["groups"]
    assert [(g["id"], g["title"]) for g in groups] == [("card", "Card"), ("reddit", "Reddit")]
    placed = [k for g in groups for k in g["settings"]]
    assert sorted(placed) == sorted(m["config_schema"]["properties"])  # none drawn after them
    assert len(groups[1]["description"]) <= 300
    assert validation.validate_manifest(m) == [] and page.manifest_problems(m) == []


def test_the_core_refuses_a_group_naming_no_setting() -> None:
    m = json.loads(MANIFEST.read_text())
    m["config_page"]["groups"][1]["settings"].append("reddit_username")
    assert validation.validate_manifest(m) != []
