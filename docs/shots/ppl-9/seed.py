"""Seeds the weekly review's week on a throwaway database: Mon 28 Dec to Sun 3 Jan (a week across two
months), as the mock's panel has it: Monday coloured with its page, Tuesday and Wednesday coloured
and untagged, Thursday (today) with something left to write, the rest to come (PPL.9)."""
import os
import sys
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from glueos import db
from glueos.domain import day_page, objects, pulse

MADRID = ZoneInfo("Europe/Madrid")
stamp = lambda at: at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def note(conn, day, text, words, hour=10):
    text = f"{text}\n\n" + " ".join(["word"] * words)
    doc = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    made = objects.create_object(conn, kind="note", blocks=doc)
    at = stamp(datetime.combine(day, datetime.min.time(), MADRID) + timedelta(hours=hour))
    with conn:
        conn.execute("UPDATE objects SET created_at = ?, updated_at = ? WHERE id = ?", (at, at, made.id))
    return made.id


conn = db.connect(sys.argv[1])
space = conn.execute("SELECT id FROM spaces ORDER BY position LIMIT 1").fetchone()[0]
doc = {"version": 1, "blocks": [{"id": "p1", "type": "markdown", "text": "Big Walk with Ana: finished #plans\n\n" + " ".join(["word"] * 330)}]}
day_page.write(conn, space, date(2026, 12, 28), tz=MADRID, blocks=doc)  # orange, strong, with its page
note(conn, date(2026, 12, 29), "Inbox and planning #job", 120)  # cyan, middle
note(conn, date(2026, 12, 30), "Some thoughts on the year, no tag", 20)  # grey, light
retro = note(conn, date(2026, 12, 27), "Write the December retro", 5)
pulse.schedule(conn, retro, "anchored_close", 3600, datetime.now(UTC) - timedelta(hours=2))  # amber today
note(conn, date(2026, 12, 27), "Last week, not in this one #holidays", 300)
if os.environ.get("PPL9_PAGE"):  # the press opens a page of the day: Thursday has one too
    page = {"version": 1, "blocks": [{"id": "p1", "type": "markdown", "text": "Last day of the year #job\n\nA short page."}]}
    day_page.write(conn, space, date(2026, 12, 31), tz=MADRID, blocks=page)
print("seeded")
