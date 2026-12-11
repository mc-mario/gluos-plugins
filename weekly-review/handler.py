"""A weekly review with an assisted retrospective about presence (PLG.45, #706).

Hybrid. On its Sunday cron (18:00, the owner may move it) or *Write this week* from the bar, this
handler gathers the week deterministically, in the owner's time zone (``ctx.policy.timezone``),
Monday 00:00 to now:

- what the owner captured each day, written, voice or photo (the Chart of the card);
- the first lines of the week's notes (at most :data:`NOTES_MAX`), for the summary;
- what is still open: what comes back to them now (``ctx.list_due``) and the questions still
  waiting for an answer (``ctx.list_questions``), and how many they answered or let go;
- this week's note, when a run already wrote one (collection ``weeks``, one record per ISO week):
  a rerun updates that note, keeping the blocks after the card (the owner's answers, their
  edits), and does not ask again.

It builds the card block itself (the Chart, the open items as a List, one button), so the numbers
in the note are counted, never written by a model. ``prompt.md`` writes the plain summary in the
owner's own words, saves the note and asks one or two questions about how the week felt on Home
(``ask_human`` with the note's id: each answer is added to the note, under its question).

The card's button is a ``handler_only`` action, answered here at once: *Skip the questions* stops
the questions from the next review on, *Ask me again next week* brings them back (``settings``).
"""

from datetime import UTC, datetime, time, timedelta

ID = "weekly-review"
WRITE = "write-this-week"
SKIP, ASK = "skip-questions", "ask-again"
SETTINGS = f"{ID}:settings"
NOTES_MAX = 30  # first lines of the week's notes the prompt reads
LINE_MAX = 160
OPEN_MAX = 8  # rows of the card's List (the catalog's most)
DUE_MAX = 6  # of which, at most, things coming back
PAGE = 200
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
KINDS = (("written", "Written"), ("voice", "Voice"), ("photo", "Photos"))


def handle(ctx, trigger, payload):
    if trigger["type"] == "action" and trigger["id"] in (SKIP, ASK):
        return set_asking(ctx, ask=trigger["id"] == ASK)
    return gather(ctx, asked_by_owner=trigger["type"] == "action")


def week_of(moment, tz):
    """``(key, monday)``: the ISO week of ``moment`` in ``tz`` (``2026-W50``) and its Monday."""
    local = moment.astimezone(tz)
    year, week, weekday = local.isocalendar()
    return f"{year}-W{week:02d}", local.date() - timedelta(days=weekday - 1)


def gather(ctx, asked_by_owner=False):
    """What ``prompt.md`` writes from, or ``None`` (no model run) for a scheduled run on a week
    with nothing in it at all."""
    tz = ctx.policy.timezone
    key, monday = week_of(ctx.at, tz)
    today = ctx.at.astimezone(tz).date()
    start = datetime.combine(monday, time(0), tzinfo=tz)  # a DST change moves no day boundary
    days = [monday + timedelta(days=n) for n in range((today - monday).days + 1)]
    counts = {kind: [0] * len(days) for kind, _ in KINDS}
    notes = []
    for row in _week_notes(ctx, start):
        day = datetime.fromisoformat(row["created_at"]).astimezone(tz).date()
        if not monday <= day <= today:
            continue
        counts[_kind(row)][(day - monday).days] += 1
        if len(notes) < NOTES_MAX:
            notes.append({"id": row["id"], "day": DAY_NAMES[day.weekday()],
                          "first_line": _first_line(row)})  # fmt: skip
    due = ctx.list_due(limit=DUE_MAX)
    asked = ctx.list_questions(start)
    waiting = [q for q in asked if q["status"] == "pending" and q["asked_by"] != f"plugin:{ID}"]
    answered = sum(q["status"] == "answered" for q in asked)
    let_go = sum(q["status"] == "unanswered" for q in asked)
    captured = sum(sum(v) for v in counts.values())
    if not asked_by_owner and not (captured or due or asked):
        return None
    ask = _asking(ctx)
    week = _week_record(ctx, key)
    note = ctx.get_object(week["note_id"]) if week else None
    if note is not None and note.get("archived_at"):
        note = None
    result = {
        "week": key,
        "title": f"Week of {monday.day} {monday:%B}",
        "from": monday.isoformat(),
        "to": today.isoformat(),
        "captured": captured,
        "notes": notes,
        "still_open": {
            "coming_back": [
                {"title": d["title"] or "A note", "since": _local_day(d, tz).isoformat()}
                for d in due
            ],
            "waiting_questions": [q["question"] for q in waiting],
        },
        "questions": {"answered": answered, "let_go": let_go},
        "card": card(days, counts, [(d, _local_day(d, tz)) for d in due], waiting, ask),
        "record_id": f"{ID}:week:{key}",
        "ask": ask and not (week and week.get("asked")),
    }
    if note is not None:
        blocks = note["blocks"].get("blocks", []) if isinstance(note["blocks"], dict) else []
        result["note"] = {
            "id": note["id"],
            "updated_at": note["updated_at"],
            "keep": [b for b in blocks if b.get("id") not in ("summary", "week")],
        }
    return result


def _week_notes(ctx, start):
    """The owner's notes created since ``start`` (each with its blocks), oldest first. Light rows
    are read from the first one updated since ``start``: a note made since was updated since."""
    after = (_utc(start), "")
    while True:
        rows = ctx.list_objects(after=after, limit=PAGE)
        for light in rows:
            if light["created_by"] != "human" or light["kind"] != "note":
                continue
            row = ctx.get_object(light["id"])
            props = row.get("props") or {}
            old = row["created_at"] < after[0]  # only edited this week
            if old or row["archived_at"] or "harness_conversation" in props:
                continue
            yield row
        if len(rows) < PAGE:
            return
        after = (rows[-1]["updated_at"], rows[-1]["id"])


def _utc(moment):
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _blocks(row):
    found = row.get("blocks", {}).get("blocks") if isinstance(row.get("blocks"), dict) else None
    return [b for b in found or [] if isinstance(b, dict)]


def _kind(row):
    types = {b.get("type") for b in _blocks(row)}
    return "voice" if "audio" in types else "photo" if "image" in types else "written"


def _first_line(row):
    if isinstance(row.get("title"), str) and row["title"].strip():
        return row["title"].strip()[:LINE_MAX]
    for block in _blocks(row):
        if block.get("type") == "markdown" and isinstance(block.get("text"), str):
            for line in block["text"].splitlines():
                text = line.lstrip("#>-*0123456789. ").strip()
                if text:
                    return text[:LINE_MAX]
    kind = _kind(row)
    return {"voice": "A voice note", "photo": "A photo"}.get(kind, "A note")


def card(days, counts, due, waiting, ask):
    """The note's card block: the week's captures per day (bars, one series per kind that has
    any), what is still open as a List (``due`` as ``(item, local day)``) and the one button."""
    series = [{"label": name, "values": counts[kind]} for kind, name in KINDS if any(counts[kind])]
    chart = {"id": "chart", "component": "Chart", "kind": "bar", "title": "Captured each day",
             "labels": [DAY_NAMES[d.weekday()] for d in days],
             "series": series or [{"label": "Captured", "values": [0] * len(days)}]}  # fmt: skip
    rows = [{"title": d["title"] or "A note", "caption": _due_caption(day, days[-1])}
            for d, day in due]  # fmt: skip
    rows += [{"title": q["question"], "caption": "Waiting for your answer"} for q in waiting]
    if rows:
        still = {"id": "open", "component": "List", "title": "Still open", "items": rows[:OPEN_MAX]}
    else:
        still = {"id": "open", "component": "Text", "variant": "caption",
                 "text": "Nothing is left waiting on you."}  # fmt: skip
    action, label = (SKIP, "Skip the questions") if ask else (ASK, "Ask me again next week")
    button = {"id": "ask", "component": "Button", "variant": "borderless", "child": "ask_label",
              "action": {"event": {"name": f"{ID}.{action}"}}}  # fmt: skip
    components = [
        {"id": "root", "component": "Column", "children": ["chart", "open", "ask"]},
        chart,
        still,
        button,
        {"id": "ask_label", "component": "Text", "text": label},
    ]
    return {"id": "week", "type": "card", "components": components}


def _local_day(due, tz):
    return datetime.fromisoformat(due["due_at"]).astimezone(tz).date()


def _due_caption(day, today):
    if day >= today:
        return "Comes back today"
    return f"Waiting since {DAY_NAMES[day.weekday()]} {day.day} {day:%b}"


def _asking(ctx):
    found = ctx.query_records("settings", limit=1)
    return found[0].data["ask"] if found else True


def _week_record(ctx, key):
    for row in ctx.query_records("weeks", limit=20):
        if row.data["week"] == key:
            return row.data
    return None


def set_asking(ctx, *, ask):
    ctx.put_record("settings", {"ask": ask}, record_id=SETTINGS)
    if ask:
        return {"done": "Your next weekly review will ask you again"}
    return {"done": "Your weekly reviews won't ask questions; the button brings them back"}
