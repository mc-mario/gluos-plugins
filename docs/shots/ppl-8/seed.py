"""Seeds the colour of your days on a throwaway database: December as the mock's variant C, the
year's months, day pages and one thing left to write (PPL.8)."""

import sys
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from glueos import db
from glueos.domain import day_page, objects, pulse

MADRID = ZoneInfo("Europe/Madrid")
TAG = {
    "cyan": "job",
    "green": "hiking",
    "purple": "reading",
    "yellow": "holidays",
    "red": "project",
    "orange": "plans",
}
WORDS = {0: 4, 1: 60, 2: 120, 3: 320, 4: 420}
# the mock's December: n notes' worth, p page, due, c colour, w words for the tip
D = {
    1: (1, 0, 0, "cyan", "December plan"),
    2: (2, 0, 0, "cyan", "Work notes"),
    4: (2, 1, 0, "green", "Bike ride"),
    5: (1, 0, 0, "green", "Bike ride"),
    7: (1, 1, 0, "purple", "Dune 3 at the cinema"),
    8: (3, 0, 0, "cyan", "Work notes"),
    9: (1, 0, 0, "cyan", "Standup"),
    11: (2, 1, 0, "yellow", "Path of Exile 2"),
    12: (0, 0, 0, "yellow", "Path of Exile 2"),
    13: (1, 0, 0, "yellow", "Path of Exile 2"),
    14: (3, 1, 0, "green", "Out with the club"),
    15: (1, 0, 0, "cyan", "Review"),
    16: (4, 1, 0, "purple", "Red Rising"),
    17: (1, 0, 0, "purple", "Red Rising, part two"),
    18: (1, 0, 0, "cyan", "Planning"),
    20: (1, 0, 0, "red", "Company dinner"),
    21: (1, 1, 0, "red", "Christmas shopping"),
    22: (2, 0, 0, "red", "Wrapping"),
    23: (2, 1, 0, "red", "Trip home"),
    24: (1, 0, 0, "red", "Christmas Eve"),
    25: (0, 0, 0, "red", "Christmas"),
    26: (1, 0, 0, "purple", "Spyro"),
    27: (1, 0, 0, "orange", "Big Walk"),
    28: (3, 1, 0, "orange", "Big Walk with Ana: finished"),
    29: (1, 0, 0, "cyan", "Inbox"),
    30: (2, 0, 0, "cyan", "Plans for 2027"),
    31: (1, 0, 1, None, "Write the December retro"),
}
YEAR = [
    (1, "cyan"),
    (2, "cyan"),
    (1, "green"),
    (3, "green"),
    (2, "yellow"),
    (1, "orange"),
    (3, "orange"),
    (2, "yellow"),
    (2, "cyan"),
    (3, "purple"),
    (2, "purple"),
]


def stamp(at):
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def note(conn, day, title, colour, words, hour=10):
    tag = f" #{TAG[colour]}" if colour else ""
    text = f"{title}{tag}\n\n" + " ".join(["word"] * words)
    doc = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    made = objects.create_object(conn, kind="note", blocks=doc)
    at = stamp(datetime.combine(day, datetime.min.time(), MADRID) + timedelta(hours=hour))
    with conn:
        conn.execute(
            "UPDATE objects SET created_at = ?, updated_at = ? WHERE id = ?", (at, at, made.id)
        )
    return made.id


conn = db.connect(sys.argv[1])
space = conn.execute("SELECT id FROM spaces ORDER BY position LIMIT 1").fetchone()[0]
for m, (n, colour) in enumerate(YEAR, 1):
    for k in range(n * 3):
        note(conn, date(2026, m, 3 + k * 2), f"{TAG[colour].title()} notes", colour, 400)
for d, (n, page, due, colour, words) in D.items():
    day = date(2026, 12, d)
    if page:
        doc = {
            "version": 1,
            "blocks": [
                {
                    "id": "p1",
                    "type": "markdown",
                    "text": f"{words}{' #' + TAG[colour] if colour else ''}\n\n"
                    + " ".join(["word"] * WORDS[n]),
                }
            ],
        }
        day_page.write(conn, space, day, tz=MADRID, blocks=doc)
    else:
        made = note(conn, day, words, colour, WORDS[n])
        if due:
            pulse.schedule(
                conn, made, "anchored_close", 3600, datetime.now(UTC) - timedelta(hours=2)
            )
print("seeded")
