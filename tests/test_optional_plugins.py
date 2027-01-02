"""PLG.3: the plugins in the repo's ``plugins/`` are optional: installed disabled, enabled per
user. Database, plugin folders and Huey are real."""

import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from glueos.plugins import cron, registry

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
FEEDS = "feeds"  # tests/test_feeds_plugin_plg48.py
FLOPPY = "floppy"  # tests/test_floppy_plugin.py
GCAL = "google-calendar"  # tests/test_google_calendar_plugin.py
KARAKEEP = "karakeep"  # tests/test_karakeep_plugin.py
REVIEW = "weekly-review"  # tests/test_weekly_review_plg45.py
OBSIDIAN = "obsidian"  # tests/test_obsidian_plugin.py
TRAKT = "trakt"  # tests/test_trakt_plugin.py
TRANSCRIBE = "transcribe"  # tests/test_transcribe_plugin.py
PROJECTS = "projects"  # tests/test_projects_plugin_prj5.py
PHOTO = "immich-daily-photo"  # tests/test_immich_daily_photo.py
WEATHER = "weather-daily"  # tests/test_weather_plugin.py
GAME = "daily-game"  # tests/test_daily_game_wgt5.py
DAILY = "daily-prompt"  # tests/test_daily_prompt.py
BANNER = "daily-unsplash-banner"  # tests/test_daily_unsplash_banner_plg74.py
TANDOOR = "tandoor"  # tests/test_tandoor_plg74.py

# installing makes no row of the per-space state: a plugin with none is off (SPC.4)
ENABLED = (
    "SELECT coalesce(max(s.enabled), 0) FROM plugins p LEFT JOIN space_plugins s USING (plugin_id)"
    " GROUP BY p.plugin_id ORDER BY p.plugin_id"
)
ENABLED_WITH_ID = ENABLED.replace("SELECT coalesce", "SELECT p.plugin_id, coalesce")


@pytest.fixture
def plugins_dir(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    return PLUGINS


def test_discover_installs_them_disabled_and_enable_disable_work(
    conn: sqlite3.Connection, plugins_dir: Path
) -> None:
    found = registry.discover(plugins_dir)
    ids = [m["id"] for m in found]
    expected = sorted(p.name for p in plugins_dir.iterdir() if (p / "plugin.json").is_file())
    assert ids == expected
    assert {
        GAME,
        DAILY,
        BANNER,
        FEEDS,
        FLOPPY,
        "gemini-live",
        GCAL,
        PHOTO,
        KARAKEEP,
        OBSIDIAN,
        PROJECTS,
        TANDOOR,
        TRAKT,
        TRANSCRIBE,
        WEATHER,
        REVIEW,
    }.issubset(ids)
    # karakeep: its curator (PLG.43); daily prompt: its prepared questions (PLG.58)
    hybrid = {KARAKEEP, REVIEW, DAILY}
    assert {m["id"] for m in found if m["mode"] == "hybrid"} == hybrid
    assert {m["mode"] for m in found if m["id"] not in hybrid} == {"deterministic"}
    for m in found:
        registry.install(conn, m)
    enabled = lambda: [r[0] for r in conn.execute(ENABLED)]  # noqa: E731
    assert enabled() == [0] * len(ids)
    registry.enable(conn, TRANSCRIBE)
    pos = ids.index(TRANSCRIBE)
    assert enabled() == [1 if i == pos else 0 for i in range(len(ids))]
    registry.disable(conn, TRANSCRIBE)
    assert enabled() == [0] * len(ids)


async def test_app_startup_installs_them_disabled_but_the_preinstalled_ones(
    db_path: Path,
    plugins_dir: Path,
    tmp_path: Path,
    make_client: Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]],
) -> None:
    async with make_client() as client:
        enable = f"/api/v1/plugins/{TRANSCRIBE}/enable"
        assert (await client.post(enable, json={})).status_code in (200, 204)
    conn = sqlite3.connect(db_path)
    rows = conn.execute(ENABLED_WITH_ID).fetchall()
    expected_ids = sorted(p.name for p in plugins_dir.iterdir() if (p / "plugin.json").is_file())
    on_by_default = {PROJECTS, REVIEW, TRANSCRIBE}
    assert rows == [(pid, 1 if pid in on_by_default else 0) for pid in expected_ids]
    conn.close()
    other = tmp_path / "other.db"
    async with make_client(
        GLUEOS_PLUGINS_DIR=str(tmp_path / "elsewhere"), GLUEOS_DB=str(other)
    ):  # without the folders
        pass
    conn = sqlite3.connect(other)
    assert conn.execute("SELECT count(*) FROM plugins").fetchone()[0] == 0
    conn.close()


def test_each_optional_plugin_has_one_cron_trigger(plugins_dir: Path) -> None:
    crons = {str(m["id"]): registry.cron_exprs(m) for m in registry.discover(plugins_dir)}
    every = (
        "bookorbit-hardcover",
        GAME,
        DAILY,
        BANNER,
        "days",
        "donetick",
        FEEDS,
        FLOPPY,
        "github-releases",
        PHOTO,
        KARAKEEP,
        "markets",
        "steam",
        TANDOOR,
        TRAKT,
        "vocabulary-review",
        WEATHER,
        REVIEW,
    )
    assert sorted(p for p, exprs in crons.items() if exprs) == sorted(every)
    several = {REVIEW: 2, KARAKEEP: 2, DAILY: 5, "markets": 3, "steam": 4}
    assert all(len(crons[p]) == several.get(p, 1) for p in every)
    often = cron.cron_matcher("0 */4 * * *")
    assert often(datetime(2026, 1, 1, 8, 0)) and not often(datetime(2026, 1, 1, 9, 0))
    assert not often(datetime(2026, 1, 1, 8, 1))
