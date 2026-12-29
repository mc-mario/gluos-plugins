"""Deals a game on the throwaway server of the core's scripts/web-check.sh --worker, and plays it so far:

    <core>/server/.venv/bin/python deal.py nonogram hard half ["The Earth" | 2026-12-29]
    <core>/server/.venv/bin/python deal.py at 2026-12-30T00:00

The settings and what is played go through the HTTP API; the handler runs as the cron runs it, at noon of the first
day from today that has that drawing, or of the day given. `at` only runs the cron at that time of the owner's, and
prints what it answered and the games kept."""

import json
import os
import sys
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from glueos import db
from glueos.plugins import registry, runtime
from glueos.policy import load_policy

FOLDER = Path(__file__).resolve().parents[3] / "plugins" / "daily-game"
sys.path.insert(0, str(FOLDER))
import handler  # noqa: E402

base = os.environ["SERVER_URL"] + "/api/v1"


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data, {"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(request) as answer:
        return json.loads(answer.read() or "null")


def run(at):
    """The cron's run at ``at``, told to the pages as the worker tells it."""
    trigger = {"type": "cron", "expr": "*/5 * * * *"}
    result, published = runtime.run_plugin(
        conn, "daily-game", trigger, {}, plugins_dir=registry.plugin_dirs(), policy=policy, at=at
    )
    runtime.announce(published)
    return result


policy, conn = load_policy(), db.connect(os.environ["GLUEOS_DB"])
if sys.argv[1] == "at":
    answer = run(datetime.fromisoformat(sys.argv[2]).replace(tzinfo=policy.timezone))
    kept = "SELECT id FROM plugin_records WHERE plugin_id = 'daily-game' AND collection != 'shown'"
    print(json.dumps({"answer": answer, "kept": [row[0] for row in conn.execute(kept)]}))
    sys.exit()

game, level, state, *which = sys.argv[1:]
day = date.today()
if which and which[0][:2] == "20":
    day = date.fromisoformat(which[0])
elif which:
    while handler.nonogram(day, level)["name"] != which[0]:
        day += timedelta(days=1)

# Saving the settings of a plugin already on runs nothing: seed.sh turned it on.
api("POST", "/plugins/daily-game/enable", {"config": {"game": game, "level": level}})
run(datetime(day.year, day.month, day.day, 12, tzinfo=policy.timezone))


def finish(grid):
    """The digits of the finished grid, by trying."""
    if 0 not in grid:
        return grid
    fits = {i: set(range(1, 10)) - {grid[p] for p in handler.PEERS[i]} for i in range(81) if not grid[i]}
    i = min(fits, key=lambda i: len(fits[i]))
    for digit in sorted(fits[i]):
        if done := finish([*grid[:i], digit, *grid[i + 1 :]]):
            return done
    return None


if game == "sudoku":
    given = handler.sudoku(day, level)
    goal = "".join(map(str, finish([int(digit) for digit in given])))
    marks = {"empty": given, "half": goal[:40] + given[40:], "done": goal}[state]
    kept = {"digits": marks}
else:
    drawing = handler.nonogram(day, level)
    ink = "k" if drawing["fill"] == "ink" else "kw"
    goal = "".join("1" if pixel in ink else "0" for pixel in "".join(drawing["rows"]))
    half = len(drawing["rows"]) // 2 * len(drawing["rows"][0])
    begun = goal[:half].replace("0", "x") + "0" * (len(goal) - half)
    kept = {"marks": {"empty": "0" * len(goal), "half": begun, "done": goal}[state]}
space = api("GET", "/spaces")[0]["id"]
api("PUT", f"/surfaces/plugin:daily-game:glance/state?space={space}", {"state": kept})
print(game, level, state, day, drawing["name"] if game == "nonogram" else "", goal)
