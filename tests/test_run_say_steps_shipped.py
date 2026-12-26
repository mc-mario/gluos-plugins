"""weekly-review's two crons and the core's retry of a cron (HRN.15, #2179)."""

import json
import sqlite3
from pathlib import Path

import pytest

from glueos.plugins import registry, runtime


def test_weekly_reviews_screen_is_not_retried_as_its_sunday(conn: sqlite3.Connection) -> None:
    """The reproduction of #2179, on the shipped manifest."""
    path = Path(__file__).resolve().parents[1] / "plugins" / "weekly-review" / "plugin.json"
    registry.install(conn, json.loads(path.read_text()))
    registry.enable(conn, "weekly-review")
    screen = "0 8,12,16,20 * * *"
    assert runtime.retry_trigger(conn, "weekly-review", "cron", cron=screen) == {
        "type": "cron", "expr": screen,
    }  # fmt: skip
    with pytest.raises(runtime.CronUnclear):
        runtime.retry_trigger(conn, "weekly-review", "cron")
