"""One game a day on Home: a nonogram that is a drawing, or a sudoku (README.md).

**The day.** The owner's own, by ``ctx.at`` in ``ctx.policy.timezone``. The cron runs every five
minutes and does nothing while the card shows the game of that day and of the settings (``shown``
says which it does). So the day turns at midnight, also one a change of clocks skips; a server that
was off then turns it when it is back; and a setting changed shows within five minutes, for saving
settings runs no plugin. Turning the plugin on always publishes.

**Solved.** The pages save their board and never tell the plugin, so the cron reads today's
board: once it is solved, the card is published again to end :data:`AFTER` after that save, and
``shown`` keeps the end so it is set once. The next day's game comes as usual.

**The game** is worked out from the date and the settings alone, so it is the same wherever the
plugin runs. A level's drawings are taken in the order of ``drawings.json`` and go round: none comes
again before all the others. A sudoku is made from the date (:func:`sudoku`).

**What is kept.** The pages keep the marks and digits, a record for each game, day and level, so a
setting changed and changed back finds its game as it was. Those of past days go when the day turns.
"""

import json
import random
from datetime import date, datetime, timedelta
from itertools import count
from pathlib import Path

ID = "daily-game"
SURFACE = f"plugin:{ID}:glance"
KEPT = {"nonogram": "nonograms", "sudoku": "sudokus"}
LEVELS = ("easy", "medium", "hard")
ONE = "today"  # the one record of `shown`
AFTER = timedelta(minutes=15)  # how long a solved game stays on Home: the author's choice


def handle(ctx, trigger, payload):
    day = ctx.at.astimezone(ctx.policy.timezone).date()
    game, level = ctx.config.get("game", "nonogram"), ctx.config.get("level", "easy")
    showing = {"day": day.isoformat(), "game": game, "level": level}
    shown = next((r.data for r in ctx.query_records("shown")), None)
    same = shown is not None and {k: shown.get(k) for k in showing} == showing
    if trigger["type"] == "cron" and same:
        solved_at = None if "ends" in shown else solved(ctx, day, game, level)
        if solved_at is None:
            return None
        ends = (solved_at + AFTER).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        publish(ctx, day, game, level, ends)
        ctx.put_record("shown", {**showing, "ends": ends}, record_id=ONE)
        return {**showing, "ends": ends}
    publish(ctx, day, game, level)
    ctx.put_record("shown", showing, record_id=ONE)
    forget(ctx, day)
    return showing


def publish(ctx, day, game, level, ends=None):
    if game == "sudoku":
        data, label = {"given": sudoku(day, level)}, "Today's sudoku"
    else:
        data = nonogram(day, level)
        rows = data["rows"]
        label = f"Today's nonogram, {len(rows)} rows of {len(rows[0])}"
    ctx.publish_surface(
        "glance",
        [
            {"id": "root", "component": "Column", "children": ["game"]},
            {
                "id": "game", "component": "Html", "widget": game, "label": label,
                "data": {"@path": "/game"}, "stateKey": f"{day.isoformat()}:{level}",
            },
        ],
        surface_id=SURFACE,
        data_model={"game": data},
        expires_at=ends,
    )  # fmt: skip


def solved(ctx, day, game, level):
    """When today's board was saved solved, as the page judges it, or ``None``."""
    record_id = f"{ID}:widget:{game}:{day.isoformat()}:{level}"
    saved = next((r for r in ctx.query_records(KEPT[game]) if r.id == record_id), None)
    if saved is None:
        return None
    if game == "sudoku":
        digits = saved.data["digits"]
        done = "0" not in digits and all(len({digits[i] for i in unit}) == 9 for unit in UNITS)
    else:
        drawing = nonogram(day, level)
        goal = "".join(
            "1" if (p == "k" if drawing["fill"] == "ink" else p != ".") else "0"
            for p in "".join(drawing["rows"])
        )
        done = saved.data["marks"].replace("x", "0") == goal
    return datetime.fromisoformat(saved.updated_at) if done else None


def forget(ctx, day):
    """Delete what was played on the days before ``day``."""
    for game, collection in KEPT.items():
        start, after, old = f"{ID}:widget:{game}:", None, []
        while True:
            page = ctx.query_page(collection, after=after, limit=200)
            old += [r.id for r in page["records"] if r.id[len(start) :][:10] < day.isoformat()]
            if not page["has_more"]:
                break
            after = page["next_after"]
        for record_id in old:
            ctx.delete_record(collection, record_id)


def nonogram(day, level):
    drawings = json.loads((Path(__file__).parent / "drawings.json").read_text(encoding="utf-8"))
    return drawings[level][day.toordinal() % len(drawings[level])]


# --- the sudoku: made backwards from a full grid, and solved as a person would at each step ---

ROWS = [[r * 9 + c for c in range(9)] for r in range(9)]
COLUMNS = [[r * 9 + c for r in range(9)] for c in range(9)]
BOXES = [
    [(b // 3 * 3 + i // 3) * 9 + b % 3 * 3 + i % 3 for i in range(9)] for b in range(9)
]
UNITS = [*ROWS, *COLUMNS, *BOXES]
PEERS = [sorted({p for unit in UNITS if i in unit for p in unit} - {i}) for i in range(81)]
CROSSINGS = [  # a box and a line that share three squares, and what each has beside them
    (shared, [i for i in box if i not in line], [i for i in line if i not in box])
    for box in BOXES
    for line in [*ROWS, *COLUMNS]
    if len(shared := [i for i in box if i in line]) == 3
]
DIGITS = [1 << d for d in range(9)]
# How few digits a level is left with; what it takes to solve is what makes the level.
FEWEST = {"easy": 36, "medium": 28, "hard": 24}


def sudoku(day: date, level: str) -> str:
    """The sudoku of ``day``: 81 digits by rows, 0 where it is blank. Digits are taken from a full
    grid two at a time, one opposite the other, while :func:`solves` still finds the rest by the
    logic of ``level``. Finding them all with no guess is what proves there is one solution. One
    that an easier logic solves too is of that level, so another is made."""
    logic = LEVELS.index(level)
    for attempt in count():
        # Of random only `random()`, which Python keeps the same for a seed from one version to the
        # next: the date gives one sudoku everywhere.
        chance = random.Random(f"{day.isoformat()} {level} {attempt}").random
        grid = full(chance)
        left = 81
        for i in sorted(range(41), key=lambda _: chance()):
            pair = {i, 80 - i}
            if left - len(pair) < FEWEST[level]:
                continue
            fewer = [0 if j in pair else digit for j, digit in enumerate(grid)]
            if solves(fewer, logic):
                grid, left = fewer, left - len(pair)
        if logic == 0 or not solves(grid, logic - 1):
            return "".join(map(str, grid))


def full(chance):
    """A full grid: the blank with the fewest digits left takes one of them by ``chance``."""
    grid, may = [0] * 81, [set(range(1, 10)) for _ in range(81)]

    def fill():
        blank = [i for i in range(81) if not grid[i]]
        if not blank:
            return True
        i = min(blank, key=lambda i: len(may[i]))
        for digit in sorted(sorted(may[i]), key=lambda _: chance()):
            lost = [p for p in PEERS[i] if not grid[p] and digit in may[p]]
            grid[i] = digit
            for p in lost:
                may[p].discard(digit)
            if all(may[p] for p in lost) and fill():
                return True
            grid[i] = 0
            for p in lost:
                may[p].add(digit)
        return False

    fill()
    return grid


def solves(grid, logic):
    """Whether ``grid`` can be finished with no guess by the logic of a level:

    0, easy: a digit has one place left in a row, a column or a box.
    1, medium: also, a square has one digit left.
    2, hard: also, a digit kept to the three squares a box and a line share goes from the rest of
    both, and two squares of a unit with the same two digits left, or two digits with the same two
    places left, take them from the others."""
    may, left = [511] * 81, 81
    waiting = [(i, 1 << digit - 1) for i, digit in enumerate(grid) if digit]
    while True:
        while waiting:
            i, bit = waiting.pop()
            if may[i] == 0:
                continue  # already set
            if not may[i] & bit:
                return False
            may[i] = 0
            left -= 1
            for p in PEERS[i]:
                may[p] &= ~bit
        if not left:
            return True
        waiting = placed(may)
        if not waiting and logic >= 1:
            waiting = [(i, bits) for i, bits in enumerate(may) if bits and not bits & bits - 1]
        if not waiting and not (logic >= 2 and narrow(may)):
            return False


def placed(may):
    """The digits with one place left in some unit. ``once`` has the bits seen in one square of
    it, ``more`` those seen in others too."""
    found = {}
    for unit in UNITS:
        once = more = 0
        for i in unit:
            more |= once & may[i]
            once |= may[i]
        if once := once & ~more:
            for i in unit:
                if bit := may[i] & once:
                    found[i] = bit & -bit
    return list(found.items())


def narrow(may):
    """Take away digits by the logic of hard; whether any went."""
    before = sum(bits.bit_count() for bits in may)
    for shared, box, line in CROSSINGS:
        there = may[shared[0]] | may[shared[1]] | may[shared[2]]
        in_box, in_line = union(may, box), union(may, line)
        for beside in (there & in_box & ~in_line, there & in_line & ~in_box):
            for i in box if beside & in_box else line:
                may[i] &= ~beside
    for unit in UNITS:
        blank = [i for i in unit if may[i]]
        for n, i in enumerate(blank):
            for j in blank[n + 1 :]:
                rest = [p for p in blank if p != i and p != j]
                if may[i] == may[j] and may[i].bit_count() == 2:
                    for p in rest:
                        may[p] &= ~may[i]
                only = (may[i] & may[j]) & ~union(may, rest)
                if only.bit_count() == 2:
                    may[i] = may[j] = only
    return sum(bits.bit_count() for bits in may) < before


def union(may, squares):
    bits = 0
    for i in squares:
        bits |= may[i]
    return bits
