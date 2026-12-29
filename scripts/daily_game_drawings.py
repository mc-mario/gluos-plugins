# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow>=11"]
# ///
"""Build the nonograms of plugins/daily-game from Nikoichu's 1-bit Pixel Icons (CC0 1.0).

    uv run scripts/daily_game_drawings.py 1-bit_Pixel_Icons_v1.3.zip [--check] [--sheet out.png]

The archive is the free download of https://nikoichu.itch.io/pixel-icons. It is read as it is, never
unpacked. daily_game_drawings.txt says which icons, by hand; each is cropped to its drawing and its
level worked out (:func:`level`). One that a person could not finish line by line without a guess
is refused, and so is one with more clues than a phone has room for. --check writes nothing and
exits 1 when drawings.json is not what would be built; --sheet draws them all, to look at."""

import argparse
import hashlib
import io
import json
import sys
import zipfile
from collections.abc import Iterable, Sequence
from functools import cache
from pathlib import Path
from typing import TypedDict

from plugin_repo import ROOT

CHOICE = ROOT / "scripts" / "daily_game_drawings.txt"
DRAWINGS = ROOT / "plugins" / "daily-game" / "drawings.json"
ARCHIVE = "af796e30ca5db0cb81805a145e9502b173262de7e7e3d93d2e3c509fc9177039"  # v1.3, its sha256
LEVELS = ("easy", "medium", "hard")
COLOURS = ("red", "orange", "yellow", "green", "blue", "purple", "grey")
FILLS = {"ink": "k", "shape": "kw"}  # which pixels are filled in: k black, w white, . none
SMALL = 170  # squares: 13 by 13, or as many in another shape
SIDE = 15
CLUES = 7  # at most, over a column
NARROW, SQUARE = 258, 13  # the page in a card of the side column, and the least a square is there


class Drawing(TypedDict):
    name: str
    fill: str
    colour: str
    rows: list[str]


# --- the solver: what a person can tell from one line at a time ---


def runs(line: Iterable[bool]) -> tuple[int, ...]:
    """The clue of a line: how long each run of filled squares is."""
    found, run = [], 0
    for filled in line:
        if filled:
            run += 1
        elif run:
            found.append(run)
            run = 0
    return (*found, run) if run else tuple(found)


@cache
def settle(clue: tuple[int, ...], line: str) -> str:
    """``line`` (``1`` filled, ``0`` empty, ``?`` not known) with every square that is the same in
    each way ``clue`` fits it. No way at all is a ``ValueError``."""
    size = len(line)
    filled, empty = [False] * size, [False] * size

    @cache
    def place(k: int, at: int) -> bool:
        """Whether ``clue[k:]`` fits ``line[at:]``; marks what each way it does fills and leaves."""
        if k == len(clue):
            if "1" in line[at:]:
                return False
            for i in range(at, size):
                empty[i] = True
            return True
        fits = False
        for start in range(at, size - clue[k] + 1):
            if "1" in line[at:start]:
                break
            end = start + clue[k]
            if "0" in line[start:end] or line[end : end + 1] == "1":
                continue
            if place(k + 1, min(end + 1, size)):
                fits = True
                for i in range(start, end):
                    filled[i] = True
                for i in [*range(at, start), *range(end, min(end + 1, size))]:
                    empty[i] = True
        return fits

    if not place(0, 0):
        raise ValueError(f"{clue} does not fit {line}")
    return "".join(
        "?" if f and e else "1" if f else "0" for f, e in zip(filled, empty, strict=True)
    )


def solve(across: Sequence[tuple[int, ...]], down: Sequence[tuple[int, ...]]) -> tuple[int, list]:
    """The rounds it takes and the grid it ends in. A round is every row, then every column, each
    settled by what is known by then, and nothing is ever guessed. So a grid with no ``?`` left is
    the one solution there is; one with some left needs a guess, or has several."""
    grid, rounds = ["?" * len(down)] * len(across), 0
    while any("?" in row for row in grid):
        rows = [settle(clue, row) for clue, row in zip(across, grid, strict=True)]
        columns = [
            settle(clue, "".join(column))
            for clue, column in zip(down, zip(*rows, strict=True), strict=True)
        ]
        after = ["".join(row) for row in zip(*columns, strict=True)]
        if after == grid:
            break
        grid, rounds = after, rounds + 1
    return rounds, grid


def squares(drawing: Drawing) -> list[list[bool]]:
    """What is filled in, row by row."""
    return [[pixel in FILLS[drawing["fill"]] for pixel in row] for row in drawing["rows"]]


def clues(filled: list[list[bool]]) -> tuple[list[tuple[int, ...]], list[tuple[int, ...]]]:
    return [runs(row) for row in filled], [runs(column) for column in zip(*filled, strict=True)]


def level(rounds: int, size: int) -> str:
    """How hard one of ``size`` squares that takes ``rounds`` is: hard when no line gives much and
    it is gone over five times or more, easy when it is small and done in two, else medium."""
    if rounds >= 5:
        return "hard"
    return "easy" if rounds <= 2 and size <= SMALL else "medium"


def judge(drawing: Drawing) -> str:
    """Its level, or a ``ValueError`` that says why it is no puzzle."""
    filled = squares(drawing)
    height, width = len(filled), len(filled[0])
    across, down = clues(filled)
    if max(height, width) > SIDE:
        raise ValueError(f"{width} by {height}: over {SIDE}")
    most = max(map(len, across))
    if width * SQUARE + clue_room(most) > NARROW:
        raise ValueError(f"{most} clues beside a row of {width}")
    if max(map(len, down)) > CLUES:
        raise ValueError(f"{max(map(len, down))} clues over a column")
    rounds, grid = solve(across, down)
    if any("?" in row for row in grid):
        raise ValueError("needs a guess")
    return level(rounds, width * height)


def clue_room(most: int) -> int:
    """The width ``most`` clues take beside a row at their smallest, as nonogram.html lays them."""
    return round(8 + 6 * most + 4.2 * (most - 1))


# --- the set ---


def pixels(png: bytes) -> list[str]:
    """The icon, a character a pixel, cropped to what is drawn."""
    from PIL import Image  # here, so that a test can use the solver without it

    image = Image.open(io.BytesIO(png)).convert("RGBA")
    rows = []
    for y in range(image.height):
        row = ""
        for x in range(image.width):
            red, _, _, alpha = image.getpixel((x, y))
            row += "." if alpha == 0 else "k" if red < 128 else "w"
        rows.append(row)
    rows = rows[next(i for i, r in enumerate(rows) if r.strip(".")) :]
    while not rows[-1].strip("."):
        rows.pop()
    left = min(len(r) - len(r.lstrip(".")) for r in rows)
    right = max(len(r.rstrip(".")) for r in rows)
    return [r[left:right] for r in rows]


def choice() -> list[tuple[str, str, str, str]]:
    lines = [line for line in CHOICE.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = [tuple(part.strip() for part in line.split("|")) for line in lines if line[0] != "#"]
    return [(name, fill, colour, icon) for name, fill, colour, icon in rows]


def build(archive: Path) -> str:
    """drawings.json: the drawings of each level, in the order the days take them."""
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != ARCHIVE:
        raise SystemExit(f"{archive} is not the v1.3 this was built from")
    found: dict[str, list[Drawing]] = {name: [] for name in LEVELS}
    with zipfile.ZipFile(io.BytesIO(data)) as icons:
        for name, fill, colour, icon in choice():
            rows = pixels(icons.read(f"Sprites/{icon}.png"))
            drawing: Drawing = {"name": name, "fill": fill, "colour": colour, "rows": rows}
            try:
                found[judge(drawing)].append(drawing)
            except ValueError as why:
                raise SystemExit(f"{name}: {why}") from None
    # By a digest of the name: mixed, the same everywhere, and one added moves no other's turn
    # among the rest.
    for drawings in found.values():
        drawings.sort(key=lambda d: hashlib.sha256(d["name"].encode()).digest())
    levels = [
        f"{json.dumps(name)}: [\n"
        + ",\n".join(json.dumps(d, ensure_ascii=False) for d in drawings)
        + "\n]"
        for name, drawings in found.items()
    ]
    return "{\n" + ",\n".join(levels) + "\n}\n"


def sheet(found: dict[str, list[Drawing]], out: Path) -> None:
    """Every drawing with its name: solved, and beside it what is filled in."""
    from PIL import Image, ImageDraw, ImageFont

    tint = dict(zip(COLOURS, ("#d98a80", "#d99a6b", "#c4a554", "#6fb58a", "#5fa9c9", "#a894d6",
                              "#dcdcd8"), strict=True))  # fmt: skip
    wide, tall, across, px = 178, 104, 9, 5
    height = sum(34 + -(-len(d) // across) * tall for d in found.values())
    image = Image.new("RGB", (across * wide, height), "white")
    draw = ImageDraw.Draw(image)
    font, top = ImageFont.load_default(12), 0
    for name, drawings in found.items():
        draw.text((8, top + 10), f"{name}: {len(drawings)}", "black", ImageFont.load_default(16))
        top += 34
        for n, d in enumerate(drawings):
            x0, y0 = (n % across) * wide + 8, top + (n // across) * tall
            for y, row in enumerate(d["rows"]):
                for x, pixel in enumerate(row):
                    for left, colour in (
                        (x0, {"k": "#1b1b1a", "w": tint[d["colour"]]}.get(pixel)),
                        (x0 + 86, "#1b1b1a" if pixel in FILLS[d["fill"]] else None),
                    ):
                        if colour:
                            at = (left + x * px, y0 + y * px)
                            draw.rectangle((*at, at[0] + px - 1, at[1] + px - 1), colour)
            draw.text((x0, y0 + 78), d["name"], "#444", font)
        top += -(-len(drawings) // across) * tall
    image.save(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--sheet", type=Path)
    args = parser.parse_args()
    built = build(args.archive)
    if args.sheet:
        sheet(json.loads(built), args.sheet)
    print(", ".join(f"{len(d)} {name}" for name, d in json.loads(built).items()))
    if args.check:
        same = DRAWINGS.is_file() and DRAWINGS.read_text(encoding="utf-8") == built
        print("drawings.json is what this builds" if same else "drawings.json is not")
        return 0 if same else 1
    DRAWINGS.write_text(built, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
