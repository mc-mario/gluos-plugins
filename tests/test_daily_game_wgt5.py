"""WGT.5: the daily game. Its drawings are each a nonogram with one solution a person reaches
line by line, its sudokus have one solution and the level they say, and one game a day is on Home,
the same wherever it is worked out, from midnight in the owner's zone.

The repo's plugin in the real app, a temporary database and Huey inline; time is passed in. What the
pages do with a mouse, a finger and the keyboard is docs/shots/wgt-5/drive.sh, in a browser."""

import json
import re
import runpy
import sqlite3
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

import daily_game_drawings as drawings
from glueos.plugins import runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
FOLDER = PLUGINS / "daily-game"
HANDLER = runpy.run_path(str(FOLDER / "handler.py"))
SET: dict[str, list[drawings.Drawing]] = json.loads((FOLDER / "drawings.json").read_text())
EVERY = [d for level in SET.values() for d in level]
LEVELS = ("easy", "medium", "hard")
MADRID, SANTIAGO = ZoneInfo("Europe/Madrid"), ZoneInfo("America/Santiago")
CARD = "plugin:daily-game:glance"
STATE = f"/api/v1/surfaces/{CARD}/state"
CRON = {"type": "cron", "expr": "*/5 * * * *"}
NOON = datetime(2026, 12, 29, 12, tzinfo=MADRID)


# --- the drawings ---


@pytest.mark.parametrize("level", LEVELS)
def test_every_drawing_has_one_solution_with_no_guess_and_is_of_its_level(level: str) -> None:
    for drawing in SET[level]:
        filled = drawings.squares(drawing)
        rounds, grid = drawings.solve(*drawings.clues(filled))
        # No square was guessed, so what is found is all there can be, and it is the drawing.
        assert grid == ["".join("01"[f] for f in row) for row in filled], drawing["name"]
        assert drawings.level(rounds, len(grid) * len(grid[0])) == level, drawing["name"]
        assert drawings.judge(drawing) == level  # and its clues have room on a phone


def test_the_solver_refuses_what_has_two_solutions_or_needs_a_guess() -> None:
    either = [[True, False], [False, True]]
    assert drawings.solve(*drawings.clues(either)) == (0, ["??", "??"])
    with pytest.raises(ValueError, match="needs a guess"):
        drawings.judge({"name": "", "fill": "ink", "colour": "grey", "rows": ["k.", ".k"]})


def test_a_line_is_settled_as_every_way_its_clue_fits_agrees() -> None:
    for clue, line, known in [
        ((3,), "?????", "??1??"), ((2, 1), "????", "1101"), ((), "???", "000"),
        ((1,), "?1??", "0100"), ((2,), "?0???", "00?1?"), ((1, 1), "1????", "10???"),
    ]:  # fmt: skip
        assert drawings.settle(clue, line) == known
    with pytest.raises(ValueError, match="does not fit"):
        drawings.settle((3,), "?0?")


def test_the_set_is_large_enough_and_no_two_are_alike() -> None:
    for level, least in zip(LEVELS, (60, 60, 30), strict=True):
        assert len(SET[level]) >= least
    names = [d["name"].casefold() for d in EVERY]
    assert len(set(names)) == len(names)
    assert all(re.fullmatch(r"[A-Z][a-zA-Z' -]{2,29}", d["name"]) for d in EVERY)

    def on(drawing: drawings.Drawing) -> set[tuple[int, int]]:
        filled = drawings.squares(drawing)
        return {(x, y) for y, row in enumerate(filled) for x, f in enumerate(row) if f}

    boards = [(d["name"], on(d)) for d in EVERY]
    for n, (name, one) in enumerate(boards):
        for other, two in boards[n + 1 :]:
            assert len(one & two) / len(one | two) < 0.9, f"{name} and {other}"


def test_the_set_is_the_one_chosen_by_hand() -> None:
    chosen = {name: (fill, colour) for name, fill, colour, _icon in drawings.choice()}
    assert {d["name"]: (d["fill"], d["colour"]) for d in EVERY} == chosen
    assert set(drawings.COLOURS) >= {d["colour"] for d in EVERY}
    page = (FOLDER / "nonogram.html").read_text()
    for colour in set(drawings.COLOURS) - {"grey"}:
        assert f"{colour}: " in page, "the page has a tint for each"


def test_none_comes_again_until_its_level_has_gone_round() -> None:
    for level in LEVELS:
        days = [date(2026, 12, 29) + timedelta(days=n) for n in range(len(SET[level]))]
        assert len({HANDLER["nonogram"](day, level)["name"] for day in days}) == len(days)


# --- the sudokus ---


def solutions(grid: list[int], most: int = 2) -> int:
    """How many ways ``grid`` can be finished, up to ``most``: by trying, knowing no logic."""
    best: tuple[int, list[int]] | None = None
    for i, digit in enumerate(grid):
        if digit:
            continue
        seen = {grid[p] for p in HANDLER["PEERS"][i]}
        fits = [d for d in range(1, 10) if d not in seen]
        if best is None or len(fits) < len(best[1]):
            best = (i, fits)
    if best is None:
        return 1
    found = 0
    for digit in best[1]:
        found += solutions([*grid[: best[0]], digit, *grid[best[0] + 1 :]], most - found)
        if found >= most:
            break
    return found


@pytest.mark.parametrize("logic", range(3), ids=LEVELS)
def test_a_sudoku_has_one_solution_and_the_level_it_says(logic: int) -> None:
    for n in range(20):
        given = HANDLER["sudoku"](date(2026, 12, 20) + timedelta(days=n), LEVELS[logic])
        assert re.fullmatch("[0-9]{81}", given)
        grid = [int(digit) for digit in given]
        assert solutions(grid) == 1
        assert HANDLER["solves"](grid, logic)
        assert not logic or not HANDLER["solves"](grid, logic - 1)
        # As a newspaper prints them: what is given is the same turned round.
        assert [bool(d) for d in grid] == [bool(d) for d in reversed(grid)]
        assert 81 - grid.count(0) >= HANDLER["FEWEST"][LEVELS[logic]]


def test_a_sudoku_is_the_same_wherever_it_is_made() -> None:
    made = HANDLER["sudoku"](date(2026, 12, 29), "medium")
    assert made == PINNED
    assert made != HANDLER["sudoku"](date(2026, 12, 30), "medium")


PINNED = "260900000000002760390005001039007002000000000600800570900500047085100000000003015"


# --- one game a day ---


@pytest.fixture
async def home(make_client: Callable[..., Any]) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(
        GLUEOS_PLUGINS_DIR=str(PLUGINS), GLUEOS_TIMEZONE="Europe/Madrid"
    ) as client:
        yield client


async def choose(client: httpx.AsyncClient, **config: str) -> None:
    done = await client.post("/api/v1/plugins/daily-game/enable", json={"config": config})
    assert done.status_code == 204, done.text


async def card(client: httpx.AsyncClient) -> dict[str, Any]:
    rows = (await client.get("/api/v1/surfaces")).json()
    (row,) = [r for r in rows if r["surface_id"] == CARD]
    (game,) = [c for c in row["a2ui_components"] if c["component"] == "Html"]
    return {**game, "data": row["a2ui_data"]["game"], "state": row["widget_state"]["state"]}


def cron(conn: sqlite3.Connection, at: datetime, tz: ZoneInfo = MADRID) -> Any:
    result, _published = runtime.run_plugin(
        conn, "daily-game", CRON, {},
        plugins_dir=PLUGINS, policy=Policy(timezone=tz), at=at.astimezone(UTC),
    )  # fmt: skip
    return result


def kept(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT id FROM plugin_records WHERE plugin_id = 'daily-game' AND collection != 'shown'"
        " ORDER BY id"
    )
    return [row[0].removeprefix("daily-game:widget:") for row in rows]


async def test_turned_on_it_is_on_home_with_an_easy_nonogram(home: httpx.AsyncClient) -> None:
    (view,) = [p for p in (await home.get("/api/v1/plugins")).json() if p["id"] == "daily-game"]
    assert view["widget_problems"] == []
    (block,) = view["home_blocks"]
    assert (block["surface_id"], block["column"], block["show"]) == (CARD, "side", "always")
    await choose(home)
    shown = await card(home)
    assert (shown["widget"], shown["state"]) == ("nonogram", None)
    assert shown["data"] in SET["easy"]
    assert shown["label"].startswith("Today's nonogram, ")
    assert shown["data"]["name"].casefold() not in shown["label"].casefold()
    for widget in ("nonogram", "sudoku"):
        page = await home.get(f"/api/v1/plugins/daily-game/widgets/{widget}")
        assert page.status_code == 200, page.text


async def test_a_run_with_nothing_new_leaves_the_card(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await choose(home)
    cron(conn, NOON)
    published = conn.execute("SELECT updated_at FROM surfaces WHERE surface_id = ?", (CARD,))
    before = published.fetchone()[0]
    assert cron(conn, NOON + timedelta(minutes=5)) is None
    after = conn.execute("SELECT updated_at FROM surfaces WHERE surface_id = ?", (CARD,))
    assert after.fetchone()[0] == before
    idle = "SELECT idle FROM runs ORDER BY rowid DESC LIMIT 1"
    assert conn.execute(idle).fetchone()[0]


async def test_the_day_turns_at_the_owners_midnight_and_takes_what_was_played(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await choose(home)
    cron(conn, NOON)
    first = await card(home)
    assert first["stateKey"] == "2026-12-29:easy"
    marks = {"marks": "1" + "0" * (len("".join(first["data"]["rows"])) - 1)}
    assert (await home.put(STATE, json={"state": marks})).status_code == 200
    assert cron(conn, datetime(2026, 12, 29, 23, 59, tzinfo=MADRID)) is None  # 22:59 UTC
    assert (await card(home))["state"] == marks
    midnight = datetime(2026, 12, 30, tzinfo=MADRID)  # still the 29th in UTC
    assert cron(conn, midnight) == {"day": "2026-12-30", "game": "nonogram", "level": "easy"}
    second = await card(home)
    assert (second["stateKey"], second["state"]) == ("2026-12-30:easy", None)
    assert second["data"] != first["data"]
    assert kept(conn) == []


async def test_each_game_and_level_of_the_day_is_kept_apart(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await choose(home)
    cron(conn, NOON)
    easy = await card(home)
    size = len("".join(easy["data"]["rows"]))
    assert (await home.put(STATE, json={"state": {"marks": "x" * size}})).status_code == 200
    await choose(home, game="sudoku", level="easy")
    assert cron(conn, NOON + timedelta(minutes=5)) is not None
    sudoku = await card(home)
    assert (sudoku["widget"], sudoku["state"]) == ("sudoku", None)
    assert sudoku["data"] == {"given": HANDLER["sudoku"](NOON.date(), "easy")}
    digits = {"digits": sudoku["data"]["given"]}
    assert (await home.put(STATE, json={"state": digits})).status_code == 200
    await choose(home, game="nonogram", level="hard")
    cron(conn, NOON + timedelta(minutes=10))
    hard = await card(home)
    assert hard["data"] in SET["hard"] and hard["state"] is None
    await choose(home, game="nonogram", level="easy")
    cron(conn, NOON + timedelta(minutes=15))
    again = await card(home)
    assert (again["data"], again["state"]) == (easy["data"], {"marks": "x" * size})
    assert kept(conn) == ["nonogram:2026-12-29:easy", "sudoku:2026-12-29:easy"]


def saved_at(conn: sqlite3.Connection, at: datetime) -> None:
    """The page's last save of today's board, at ``at`` (the database stamps it by the wall)."""
    stamp = at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with conn:
        conn.execute(
            "UPDATE plugin_records SET updated_at = ? WHERE plugin_id = 'daily-game'"
            " AND collection != 'shown'",
            (stamp,),
        )


def ends(conn: sqlite3.Connection) -> str | None:
    found = conn.execute("SELECT expires_at FROM surfaces WHERE surface_id = ?", (CARD,))
    return found.fetchone()[0]


def solution(given: str) -> str:
    grid = [int(d) for d in given]

    def fill() -> bool:
        if 0 not in grid:
            return True
        i = grid.index(0)
        for digit in set(range(1, 10)) - {grid[p] for p in HANDLER["PEERS"][i]}:
            grid[i] = digit
            if fill():
                return True
        grid[i] = 0
        return False

    assert fill()
    return "".join(map(str, grid))


async def test_a_solved_nonogram_leaves_home_fifteen_minutes_after_and_the_next_day_comes(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await choose(home)
    cron(conn, NOON)
    drawing = (await card(home))["data"]
    goal = "".join(
        "1" if (p == "k" if drawing["fill"] == "ink" else p != ".") else "0"
        for p in "".join(drawing["rows"])
    )
    wrong = ("0" if goal[0] == "1" else "1") + goal[1:]
    assert (await home.put(STATE, json={"state": {"marks": wrong}})).status_code == 200
    assert cron(conn, NOON + timedelta(minutes=5)) is None and ends(conn) is None
    marks = {"marks": goal.replace("0", "x")}  # the empty squares marked, as a player may
    assert (await home.put(STATE, json={"state": marks})).status_code == 200
    saved_at(conn, NOON + timedelta(minutes=7))
    done = cron(conn, NOON + timedelta(minutes=10))
    assert done == {"day": "2026-12-29", "game": "nonogram", "level": "easy",
                    "ends": "2026-12-29T11:22:00.000Z"}  # 12:22 in Madrid  # fmt: skip
    assert ends(conn) == "2026-12-29T11:22:00.000Z"
    assert cron(conn, NOON + timedelta(minutes=15)) is None  # its end is set once
    assert ends(conn) == "2026-12-29T11:22:00.000Z"
    tomorrow = cron(conn, datetime(2026, 12, 30, tzinfo=MADRID))
    assert tomorrow == {"day": "2026-12-30", "game": "nonogram", "level": "easy"}
    assert ends(conn) is None and (await card(home))["state"] is None


async def test_a_solved_sudoku_ends_too_and_one_with_a_digit_twice_does_not(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await choose(home, game="sudoku")
    cron(conn, NOON)
    solved = solution((await card(home))["data"]["given"])
    two = solved.index("2")
    twice = solved[:two] + "1" + solved[two + 1 :]  # full, with a 1 twice in that row
    assert (await home.put(STATE, json={"state": {"digits": twice}})).status_code == 200
    assert cron(conn, NOON + timedelta(minutes=5)) is None and ends(conn) is None
    assert (await home.put(STATE, json={"state": {"digits": solved}})).status_code == 200
    saved_at(conn, NOON + timedelta(minutes=6))
    assert cron(conn, NOON + timedelta(minutes=10))["ends"] == "2026-12-29T11:21:00.000Z"


async def test_a_server_off_for_days_shows_today_and_deletes_every_past_game(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await choose(home)
    cron(conn, NOON)
    with conn:  # more than a page of them
        conn.executemany(
            "INSERT INTO plugin_records (id, plugin_id, space_id, collection, data)"
            " SELECT ?, plugin_id, space_id, 'nonograms', jsonb('{\"marks\":\"0\"}')"
            " FROM plugin_records WHERE collection = 'shown'",
            [(f"daily-game:widget:nonogram:{date(2026, 1, 1) + timedelta(days=n)}:easy",)
             for n in range(250)],
        )  # fmt: skip
    assert len(kept(conn)) == 250
    assert cron(conn, datetime(2027, 1, 3, 9, 20, tzinfo=MADRID))["day"] == "2027-01-03"
    assert (await card(home))["stateKey"] == "2027-01-03:easy"
    assert kept(conn) == []


async def test_a_day_with_no_midnight_turns_when_it_starts(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    """In Santiago the clocks of 6 September 2026 go from 23:59 to 01:00."""
    await choose(home)
    last = datetime(2026, 9, 5, 23, 55, tzinfo=SANTIAGO)
    assert cron(conn, last, SANTIAGO)["day"] == "2026-09-05"
    after = last.astimezone(UTC) + timedelta(minutes=5)
    assert after.astimezone(SANTIAGO).hour == 1
    assert cron(conn, after, SANTIAGO)["day"] == "2026-09-06"


async def test_a_day_that_has_an_hour_twice_turns_once(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    """In Santiago the clocks of 4 April 2026 go from 23:59 back to 23:00."""
    await choose(home)
    start = datetime(2026, 4, 4, 23, 0, tzinfo=SANTIAGO).astimezone(UTC)
    days = [cron(conn, start + timedelta(minutes=30 * n), SANTIAGO) for n in range(5)]
    assert [d and d["day"] for d in days] == ["2026-04-04", None, None, None, "2026-04-05"]


async def test_the_pages_know_every_token_they_use_and_reach_nothing(
    home: httpx.AsyncClient,
) -> None:
    for name in ("nonogram", "sudoku"):
        page = (FOLDER / f"{name}.html").read_text()
        assert not re.search(r"https?://|fetch\(|localStorage|@import|url\(", page)
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", page), "colours are tokens"
