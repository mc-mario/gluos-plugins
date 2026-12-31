"""The colour of your days: the month as one band of its days and the year under it (README.md).

**The rule of a day** is :func:`day_colour`, one plain function on what a day's notes hold (their
words and their tags), kept apart so the weekly review can draw its week by the same rule. A day
takes the colour that weighs most among the tags of its notes, each tag weighing the words of the
note it is in; its strength steps up with what was written that day (:data:`STRENGTHS`). Notes
written with no tag make it ``grey``; a day with no note has no colour and stays the track.

**The year** is :func:`month_colour` of each month: the colour that weighed most in it, its
strength from what was written in it beside the year's busiest month.

**What is kept.** One record per note of this year (``notes``: its day, words, tags and the line
that names it), so a save reads one note and not the year. The night's cron, and turning the
plugin on, walk the notes changed since the year began and drop the records of notes gone, as
``on_object_archived`` and ``on_object_deleted`` do at once. ``shown`` keeps a digest of the card
last drawn, so a run that changes nothing draws nothing.

**Pressing a day** runs ``open-day``: its page when it has one, else Notes on that day.
"""

import hashlib
import json
import re
from datetime import UTC, date, datetime, time

ID = "days"
SURFACE = f"plugin:{ID}:month"
PAGE = 200  # light rows read at a time
LINE_MAX = 120
SIX = ("red", "orange", "yellow", "green", "cyan", "purple")  # a tag's colour code 1..6, in order
# How strong a day's colour is (the share of the colour's ink in its pale wash, the mock's variant
# C), by the words written that day: a few lines, a note's worth, a lot.
STRENGTHS = ((50, 38), (300, 52), (None, 70))
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")  # fmt: skip
WORD = re.compile(r"\w+")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TAGGED = re.compile(r"(?<!\S)#[^\s#]+")  # a tag in a line: the apps' labels leave them out


# --- the rule: a day's colour, a month's colour ---------------------------------------------------


def tag_colour(name):
    """The colour a tag takes from its name, as the apps draw it (the Web's ``tagColours.ts``):
    FNV-1a 32 of its UTF-8 bytes, mod 6, as an index into :data:`SIX`."""
    hashed = 0x811C9DC5
    for byte in name.encode("utf-8"):
        hashed = ((hashed ^ byte) * 0x01000193) % 2**32
    return SIX[hashed % 6]


def weights(notes):
    """``{colour: weight}`` of ``notes`` (each ``{"words", "tags"}``), in the order the colours
    first come: every tag of a note weighs that note's words (one at least)."""
    found = {}
    for note in notes:
        for tag in note["tags"]:
            colour = tag_colour(tag)
            found[colour] = found.get(colour, 0) + max(note["words"], 1)
    return found


def strength(words):
    """How strong a day's colour is for the ``words`` written that day (:data:`STRENGTHS`)."""
    return next(k for most, k in STRENGTHS if most is None or words < most)


def day_colour(notes):
    """A day's colour from its notes (each ``{"words": int, "tags": [str]}``): ``None`` when it has
    none (the track), else ``{"c": <one of SIX, or "grey" when no note has a tag>, "k": <strength
    in percent>}``. Of two colours that weigh the same, the one that came first wins."""
    if not notes:
        return None
    found = weights(notes)
    colour = max(found, key=found.get) if found else "grey"  # max keeps the first of a tie
    return {"c": colour, "k": strength(sum(note["words"] for note in notes))}


def month_colour(notes, busiest):
    """A month's colour from all its notes: the colour that weighed most, at ``30 + 12 n``, ``n``
    from 1 to 3 as its words stand beside ``busiest``, the words of the year's busiest month."""
    if not notes:
        return None
    found = weights(notes)
    colour = max(found, key=found.get) if found else "grey"
    share = sum(note["words"] for note in notes) / max(busiest, 1)
    return {"c": colour, "k": 30 + 12 * (3 if share > 2 / 3 else 2 if share > 1 / 3 else 1)}


# --- the run --------------------------------------------------------------------------------------


def handle(ctx, trigger, payload):
    today = ctx.at.astimezone(ctx.policy.timezone).date()
    kind = trigger["type"]
    if kind == "action":
        return open_day(ctx, payload, today) if trigger["id"] == "open-day" else None
    if kind == "on_object_saved":
        keep(ctx, payload["object_id"], today)
    elif kind in ("on_object_archived", "on_object_deleted"):
        ctx.delete_record("notes", payload["object_id"])
    else:  # the night's cron, or turned on: the card is drawn again whatever it was
        walk(ctx, today)
        return publish(ctx, today, again=True)
    return publish(ctx, today)


def open_day(ctx, payload, today):
    """A pressed day: ``{"open": <its page>}``, or Notes on that day."""
    day = payload.get("day") if isinstance(payload, dict) else None
    if not isinstance(day, str) or not DAY.match(day):
        return {"done": "That day is not one"}
    try:
        if date.fromisoformat(day) > today:
            return {"done": "That day has not come yet"}
    except ValueError:
        return {"done": "That day is not one"}
    page = ctx.day_page(day)
    return {"open": page["id"]} if page else {"open": "day", "day": day}


def since(today):
    return date(today.year, 1, 1)


def utc(moment):
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def kept_notes(ctx):
    """Every record of ``notes``, page by page (a read stops at 200)."""
    found, after = [], None
    while True:
        page = ctx.query_page("notes", after=after, limit=200)
        found += page["records"]
        if not page["has_more"]:
            return found
        after = page["next_after"]


def walk(ctx, today):
    """Bring ``notes`` up to date: read the notes changed since the year began (a note made this
    year was changed since), each one again only when it changed, and drop the records of the
    notes not seen (gone, archived, or no longer the owner's)."""
    kept = {r.id: r.data for r in kept_notes(ctx)}
    start = datetime.combine(since(today), time(), ctx.policy.timezone)
    after, seen = (utc(start), ""), set()
    while True:
        rows = ctx.list_objects(after=after, limit=PAGE)
        for light in rows:
            if light["created_by"] != "human" or light["kind"] != "note":
                continue
            same = light["id"] in kept and kept[light["id"]]["updated_at"] == light["updated_at"]
            if same or keep(ctx, light["id"], today):  # a note unchanged is not read again
                seen.add(light["id"])
        if len(rows) < PAGE:
            break
        after = (rows[-1]["updated_at"], rows[-1]["id"])
    for gone in kept.keys() - seen:
        ctx.delete_record("notes", gone)


def keep(ctx, object_id, today):
    """Keep what a note says of its day, or drop its record when it is not one of this year's
    notes of the owner's; whether it is kept."""
    try:
        row = ctx.get_object(object_id)
    except ctx.ToolError:  # a note that is never a plugin's to read (the assistant's own)
        row = None
    props = (row or {}).get("props") or {}
    if (
        row is None or row.get("archived_at") or row.get("kind") != "note"
        or row.get("created_by") != "human" or "harness_conversation" in props
    ):  # fmt: skip
        ctx.delete_record("notes", object_id)
        return False
    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    day = props.get("day_page") if isinstance(props.get("day_page"), str) else None
    day = day or created.astimezone(ctx.policy.timezone).date().isoformat()
    if day < since(today).isoformat():
        ctx.delete_record("notes", object_id)
        return False
    tags = [t for t in props.get("tags") or [] if isinstance(t, str)][:50]
    data = {"day": day, "words": words(row), "tags": [t[:200] for t in tags],
            "title": first_line(row), "updated_at": row["updated_at"]}  # fmt: skip
    ctx.put_record("notes", data, record_id=object_id)
    return True


def blocks(row):
    doc = row.get("blocks")
    found = doc.get("blocks") if isinstance(doc, dict) else None
    return [b for b in found or [] if isinstance(b, dict)]


def words(row):
    texts = [row.get("title") or ""]
    texts += [b["text"] for b in blocks(row) if isinstance(b.get("text"), str)]
    return sum(len(WORD.findall(text)) for text in texts)


def first_line(row):
    """The line that names a note: its title, else its first line of words (as weekly-review),
    without its tags; a line of only tags says them, without their ``#``."""
    if isinstance(row.get("title"), str) and row["title"].strip():
        return row["title"].strip()[:LINE_MAX]
    for block in blocks(row):
        if block.get("type") == "markdown" and isinstance(block.get("text"), str):
            for line in block["text"].splitlines():
                text = " ".join(TAGGED.sub(" ", line).lstrip("#>-*0123456789. []").split())
                text = text or " ".join(t.lstrip("#") for t in TAGGED.findall(line))
                if text:
                    return text[:LINE_MAX]
    types = {b.get("type") for b in blocks(row)}
    return "A voice note" if "audio" in types else "A photo" if "image" in types else "A note"


# --- what the card shows --------------------------------------------------------------------------


def short(day):
    return f"{day.day} {MONTHS[day.month - 1][:3]}"


def days_in(year, month):
    return ((date(year + month // 12, month % 12 + 1, 1)) - date(year, month, 1)).days


def due_days(ctx, today):
    """``{day: the title of the first thing left to write that day}`` for this month's days."""
    found = {}
    for item in ctx.list_due(limit=50):
        due = item.get("due_at")
        if not isinstance(due, str):
            continue
        day = datetime.fromisoformat(due.replace("Z", "+00:00")).astimezone(ctx.policy.timezone)
        if (day.year, day.month) == (today.year, today.month):
            found.setdefault(day.date().isoformat(), (item.get("title") or "").strip()[:LINE_MAX])
    return found


def drawn(ctx, today):
    """The card's data: the month's days and the year's months, colours as names and strengths."""
    by_day = {}
    for record in kept_notes(ctx):
        by_day.setdefault(record.data["day"], []).append(record.data)
    due = due_days(ctx, today)
    month = []
    for n in range(1, days_in(today.year, today.month) + 1):
        day = date(today.year, today.month, n)
        iso, notes = day.isoformat(), by_day.get(day.isoformat(), [])
        if day > today:
            month.append({"day": iso, "ahead": True, "says": short(day)})
            continue
        page = ctx.day_page(iso)
        named = first_line(page) if page and (page.get("title") or blocks(page)) else None
        named = named or (notes[0]["title"] if notes else None) or due.get(iso) or None
        bits = [named] if named else []
        bits += [*(["Page of the day"] if page else []), *(["To write"] if iso in due else [])]
        says = " · ".join([short(day), *(bits or ["Nothing written"])])
        month.append({
            "day": iso, "colour": day_colour(notes), "page": bool(page), "due": iso in due,
            "today": day == today, "says": says,
        })  # fmt: skip
    per_month = [[] for _ in range(12)]
    for day, notes in by_day.items():
        if day[:4] == str(today.year):
            per_month[int(day[5:7]) - 1] += notes
    busiest = max(sum(n["words"] for n in notes) for notes in per_month)
    year = []
    for m, notes in enumerate(per_month, 1):
        found = weights(notes)
        top = max(found, key=found.get) if found else None
        tag = next((t for n in notes for t in n["tags"] if tag_colour(t) == top), None)
        says = MONTHS[m - 1] + (
            f" · #{tag}" if tag else "" if notes or m > today.month else " · Nothing written"
        )
        year.append({"colour": month_colour(notes, busiest), "ahead": m > today.month,
                     "now": m == today.month, "says": says})  # fmt: skip
    first_due = next(iter(sorted(due.items())), None)
    last = today.day == days_in(today.year, today.month)
    aside = (
        f"{first_due[1]}, to write" if first_due and first_due[1] else "Last day" if last else ""
    )
    new_year = f"{today.year + 1} starts tomorrow" if (today.month, today.day) == (12, 31) else ""
    return {
        "month": {"name": MONTHS[today.month - 1], "aside": aside, "days": month},
        "year": {"name": str(today.year), "aside": new_year, "months": year},
    }


def publish(ctx, today, again=False):
    data = drawn(ctx, today)
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    shown = next((r.data for r in ctx.query_records("shown")), None)
    if shown == {"drawn": digest} and not again:
        return None
    label = f"The colour of your days: {data['month']['name']} and {data['year']['name']}"
    ctx.publish_surface(
        "glance",
        [
            {"id": "root", "component": "Column", "children": ["days"]},
            {"id": "days", "component": "Html", "widget": "month", "label": label,
             "data": {"@path": "/days"}},
        ],
        surface_id=SURFACE,
        data_model={"days": data},
    )  # fmt: skip
    ctx.put_record("shown", {"drawn": digest}, record_id="card")
    return {"month": data["month"]["name"], "drawn": True}
