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

The Week screen (PLG.47) is filled here too, section by section, on every run: the Sunday cron,
*Write this week*, either button, and a refresh cron a few times a day (``REFRESH``: it only
fills the screen, so it never reaches the model). Opening the screen runs nothing. Its rows, and
the card's, open their note through ``open-note``, another ``handler_only`` action; a question
about no note opens Now on Home with that question in view, where it is answered.

**The week in colour** (PPL.9, mc-mario/gluos#3138): the screen's first section draws the week as
seven cells, each the colour of its day, in an HTML widget (``week.html``). The colour is PPL.8's
rule, the one the ``days`` plugin draws its month with: :func:`day_colour`, a copy of that plugin's
(plugins cannot import each other), kept the same by ``tests/fixtures/day-colours.json``, a table
of cases both plugins' tests run. A dot marks a day that has its page, an amber edge a day with
something left to write, and the days to come are outlined. Pressing a day runs ``open-day``: its
page when it has one, else Notes on that day. Nothing is counted: no number of notes, no tick.
"""

import re
from datetime import UTC, date, datetime, time, timedelta

ID = "weekly-review"
WRITE = "write-this-week"
SKIP, ASK, OPEN = "skip-questions", "ask-again", "open-note"
OPEN_DAY = "open-day"
REFRESH = "0 8,12,16,20 * * *"  # the cron that only fills the screen (manifest's expression)
SETTINGS = f"{ID}:settings"
NOTES_MAX = 30  # first lines of the week's notes the prompt reads
LINE_MAX = 160
OPEN_MAX = 8  # rows of the card's List (the catalog's most)
DUE_MAX = 6  # of which, at most, things coming back
SCREEN_DUE = 50  # things coming back, read for the screen
OWN_KINDS = ("note", "canvas")  # what the screen lists of them: a plugin's cards have its own place
PAST_MAX = 8  # past weeks on the screen
PAGE = 200
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
KINDS = (("written", "Written"), ("voice", "Voice"), ("photo", "Photos"))
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
SIX = ("red", "orange", "yellow", "green", "cyan", "purple")  # a tag's colour code 1..6, in order
# How strong a day's colour is (the share of the colour's ink in its pale wash), by the words
# written that day: a few lines, a note's worth, a lot. The same steps as the days plugin.
STRENGTHS = ((50, 38), (300, 52), (None, 70))
WORD = re.compile(r"\w+")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TAGGED = re.compile(r"(?<!\S)#[^\s#]+")  # a tag in a line: the tooltip leaves them out


def handle(ctx, trigger, payload):
    if trigger["type"] == "action" and trigger["id"] == OPEN:
        return open_note(ctx, payload)
    if trigger["type"] == "action" and trigger["id"] == OPEN_DAY:
        return open_day(ctx, payload)
    if trigger["type"] == "action" and trigger["id"] in (SKIP, ASK):
        done = set_asking(ctx, ask=trigger["id"] == ASK)
        publish_screen(ctx, this_week(ctx))
        return done
    week = this_week(ctx)
    publish_screen(ctx, week)
    if trigger["type"] == "cron" and trigger.get("expr") == REFRESH:
        return None
    return gather(ctx, asked_by_owner=trigger["type"] == "action", week=week)


def week_of(moment, tz):
    """``(key, monday)``: the ISO week of ``moment`` in ``tz`` (``2026-W50``) and its Monday."""
    local = moment.astimezone(tz)
    year, week, weekday = local.isocalendar()
    return f"{year}-W{week:02d}", local.date() - timedelta(days=weekday - 1)


def this_week(ctx):
    """The week so far, counted in the owner's time zone: what the review and the screen show."""
    tz = ctx.policy.timezone
    key, monday = week_of(ctx.at, tz)
    today = ctx.at.astimezone(tz).date()
    start = datetime.combine(monday, time(0), tzinfo=tz)  # a DST change moves no day boundary
    days = [monday + timedelta(days=n) for n in range((today - monday).days + 1)]
    counts = {kind: [0] * len(days) for kind, _ in KINDS}
    notes = []
    written = {}  # what each day holds, for its colour: {iso day: [{words, tags, title}]}
    previous = 0  # captured the week before: the figure's comparison with itself
    for row in _week_notes(ctx, start - timedelta(days=7)):
        day = datetime.fromisoformat(row["created_at"]).astimezone(tz).date()
        lived = _lived_on(row, day)
        if monday <= lived <= monday + timedelta(days=6):
            written.setdefault(lived.isoformat(), []).append(_what_it_holds(row))
        if monday - timedelta(days=7) <= day < monday:
            previous += 1
            continue
        if not monday <= day <= today:
            continue
        counts[_kind(row)][(day - monday).days] += 1
        if len(notes) < NOTES_MAX:
            notes.append({"id": row["id"], "day": DAY_NAMES[day.weekday()],
                          "first_line": _first_line(row)})  # fmt: skip
    due = [(d, _local_day(d, tz)) for d in ctx.list_due(limit=SCREEN_DUE)]
    asked = ctx.list_questions(start)
    waiting = [q for q in asked if q["status"] == "pending" and q["asked_by"] != f"plugin:{ID}"]
    return {"key": key, "monday": monday, "today": today, "days": days, "counts": counts,
            "notes": notes, "due": due, "asked": asked, "waiting": waiting,
            "previous": previous, "written": written}  # fmt: skip


def gather(ctx, asked_by_owner=False, week=None):
    """What ``prompt.md`` writes from, or ``None`` (no model run) for a scheduled run on a week
    with nothing in it at all."""
    week = week or this_week(ctx)
    key, monday, today, days = week["key"], week["monday"], week["today"], week["days"]
    counts, notes, waiting, asked = week["counts"], week["notes"], week["waiting"], week["asked"]
    due = week["due"][:DUE_MAX]
    answered = sum(q["status"] == "answered" for q in asked)
    let_go = sum(q["status"] == "unanswered" for q in asked)
    captured = sum(sum(v) for v in counts.values())
    if not asked_by_owner and not (captured or due or asked):
        return None
    ask = _asking(ctx)
    record = _week_record(ctx, key)
    note = ctx.get_object(record["note_id"]) if record else None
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
                {"title": d["title"] or "A note", "since": day.isoformat()} for d, day in due
            ],
            "waiting_questions": [q["question"] for q in waiting],
        },
        "questions": {"answered": answered, "let_go": let_go},
        "card": card(days, counts, due, waiting, ask),
        "record_id": f"{ID}:week:{key}",
        "ask": ask and not (record and record.get("asked")),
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
    rows = [{"title": d["title"] or "A note", "caption": _due_caption(day, days[-1]),
             **_open_row(d["object_id"])} for d, day in due]  # fmt: skip
    rows += [{"title": q["question"], "caption": "Waiting for your answer", **_question_row(q)}
             for q in waiting]  # fmt: skip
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


# --- the Week screen (PLG.47) ---


def section_id(section):
    return f"plugin:{ID}:screen:week:{section}"


def publish_screen(ctx, week):
    """Fill the Week screen's sections from ``week`` (:func:`this_week`)."""
    for section, components in screen_sections(ctx, week).items():
        ctx.publish_surface("screen", components, surface_id=section_id(section))
    label = f"The week in colour: {_span(week['monday'])}"
    ctx.publish_surface(
        "screen",
        [
            {"id": "root", "component": "Column", "children": ["week"]},
            {"id": "week", "component": "Html", "widget": "week", "label": label,
             "data": {"@path": "/week"}},
        ],
        surface_id=section_id("colours"),
        data_model={"week": week_in_colour(ctx, week)},
    )  # fmt: skip


def screen_sections(ctx, week):
    """``{section: components}``: the week's captures with the commands, what is still open, the
    week's numbers and the past weeks' reviews. A section with nothing to show is empty, so the
    screen leaves it out."""
    monday, counts, asked = week["monday"], week["counts"], week["asked"]
    # the review's own questions: what *Skip the questions* skips, so it is offered beside them
    own = [q for q in asked if q["status"] == "pending" and q["asked_by"] == f"plugin:{ID}"]
    full = [monday + timedelta(days=n) for n in range(7)]  # the whole week, the rest still empty
    pad = 7 - len(week["days"])
    series = [{"label": name, "values": counts[kind] + [0] * pad}
              for kind, name in KINDS if any(counts[kind])]  # fmt: skip
    per_day = [sum(counts[kind][n] for kind, _ in KINDS) for n in range(len(week["days"]))]
    captured = sum(per_day)
    chart = {"id": "chart", "component": "Chart", "kind": "bar", "title": "What you captured",
             "caption": _captured_caption(captured, per_day, week["days"]),
             "labels": [DAY_NAMES[d.weekday()] for d in full],
             "series": series or [{"label": "Captured", "values": [0] * 7}]}  # fmt: skip
    ask = _asking(ctx)
    record = _week_record(ctx, week["key"])
    note = ctx.get_object(record["note_id"]) if record else None
    said = []  # what the buttons under it do, only where the page does not show it
    if note is None or note.get("archived_at"):
        said.append("Write this week makes a note of what you captured and what is still open.")
    if not ask:
        said.append("Your weekly reviews don't ask you questions.")
    elif said:
        said.append("It may ask you a question or two about your week.")
    buttons = _button("write", WRITE, "Write this week", "primary")
    if not ask:
        buttons += _button("ask", ASK, "Ask me again next week", "default")
    elif own:
        buttons += _button("ask", SKIP, "Skip the questions", "default")
    about = [{"id": "about", "component": "Text", "variant": "caption", "text": " ".join(said)}]
    about = about if said else []
    acts = [b["id"] for b in buttons if b["component"] == "Button"]
    days = [
        {"id": "root", "component": "Column",
         "children": ["chart", *(a["id"] for a in about), "acts"]},
        chart,
        *about,
        {"id": "acts", "component": "Row", "children": acts},
        *buttons,
    ]  # fmt: skip
    rows = [{"title": q["question"], "caption": "Waiting for your answer", **_question_row(q)}
            for q in own + week["waiting"]]  # fmt: skip
    rows += [{"title": d["title"] or "A note", "caption": _due_caption(day, week["today"]),
              **_open_row(d["object_id"])}
             for d, day in week["due"] if d["kind"] in OWN_KINDS]  # fmt: skip
    still = {"id": "list", "component": "List", "title": "Still open", "items": rows[:50]}
    stats = []
    if captured or week["previous"]:  # no figure without its comparison; none, none
        last = week["previous"]
        stats.append({"id": "captures", "component": "Stat", "label": "Captures",
                      "value": str(captured),
                      "caption": f"Last week: {last}" if last else "None last week"})  # fmt: skip
    if asked:
        answered = sum(q["status"] == "answered" for q in asked)
        stats.append({"id": "answered", "component": "Stat", "label": "Questions answered",
                      "value": f"{answered} of {len(asked)}"})  # fmt: skip
    numbers = (
        [{"id": "root", "component": "Row", "children": [s["id"] for s in stats]}, *stats]
        if stats
        else [{"id": "root", "component": "Column", "children": []}]
    )
    past = _past_weeks(ctx, week["key"])
    earlier = {"id": "list", "component": "List", "title": "Past weeks", "items": past}
    return {
        "days": days,
        "open": _lone(still if rows else None),
        "numbers": numbers,
        "past": _lone(earlier if past else None),
    }


def _lone(component):
    """A section holding ``component``, or an empty one (left out of the screen) for ``None``."""
    if component is None:
        return [{"id": "root", "component": "Column", "children": []}]
    return [{"id": "root", "component": "Column", "children": [component["id"]]}, component]


def _button(component_id, action, label, variant):
    """A Button and its Text label."""
    event = {"event": {"name": f"{ID}.{action}"}}
    button = {"id": component_id, "component": "Button", "variant": variant,
              "child": f"{component_id}_label", "action": event}  # fmt: skip
    return [button, {"id": f"{component_id}_label", "component": "Text", "text": label}]


def _open_row(object_id, key="id"):
    if not isinstance(object_id, str) or not object_id:
        return {}
    event = {"name": f"{ID}.{OPEN}", "context": {key: object_id}}
    return {"action": {"label": "Open", "action": {"event": event}}}


def _question_row(question):
    """A waiting question's Open: its note, else the question itself on Now."""
    return _open_row(question.get("object_id")) or _open_row(question["node_id"], key="node")


def _captured_caption(captured, per_day, days):
    if not captured:
        return "Nothing captured yet this week"
    words = "1 capture so far" if captured == 1 else f"{captured} captures so far"
    most = max(per_day)
    if per_day.count(most) == 1 and len(days) > 1:
        words += f" · most on {days[per_day.index(most)]:%A}"
    return words


def _past_weeks(ctx, key):
    """The reviews of earlier weeks, newest first: a row each that opens its note."""
    weeks = sorted((r.data for r in ctx.query_records("weeks", limit=50)
                    if r.data["week"] != key), key=lambda w: w["week"], reverse=True)  # fmt: skip
    rows = []
    for week in weeks:
        note = ctx.get_object(week["note_id"])
        if note is None or note.get("archived_at"):
            continue
        year, number = (int(part) for part in week["week"].split("-W"))
        first = date.fromisocalendar(year, number, 1)
        last = first + timedelta(days=6)
        span = (f"{first.day} to {last.day} {last:%B}" if first.month == last.month
                else f"{first.day} {first:%B} to {last.day} {last:%B}")  # fmt: skip
        rows.append({"title": f"Week {number}", "caption": span, **_open_row(note["id"])})
        if len(rows) == PAST_MAX:
            break
    return rows


def open_note(ctx, payload):
    """A row's Open: ``{"open": <id>}`` for a note that is still there; for a question about no
    note (``{"node": <id>}``), ``{"open": "now", "node": <id>}`` while it still waits."""
    payload = payload if isinstance(payload, dict) else {}
    if "node" in payload:
        week_ago = ctx.at - timedelta(days=7)  # this week's questions, however late the week is
        waiting = {q["node_id"] for q in ctx.list_questions(week_ago) if q["status"] == "pending"}
        if payload["node"] not in waiting:
            return {"done": "That question is no longer waiting"}
        return {"open": "now", "node": payload["node"]}
    object_id = payload.get("id")
    found = ctx.get_object(object_id) if isinstance(object_id, str) and object_id else None
    if found is None or found.get("archived_at"):
        return {"done": "That note is no longer here"}
    return {"open": found["id"]}


# --- the week in colour (PPL.9) ---


def tag_colour(name):
    """The colour a tag takes from its name, as the apps draw it (the Web's ``tagColours.ts``):
    FNV-1a 32 of its UTF-8 bytes, mod 6, as an index into :data:`SIX`."""
    hashed = 0x811C9DC5
    for byte in name.encode("utf-8"):
        hashed = ((hashed ^ byte) * 0x01000193) % 2**32
    return SIX[hashed % 6]


def strength(words):
    """How strong a day's colour is for the ``words`` written that day (:data:`STRENGTHS`)."""
    return next(k for most, k in STRENGTHS if most is None or words < most)


def day_colour(notes):
    """A day's colour from its notes (each ``{"words": int, "tags": [str]}``): ``None`` when it has
    none (the track), else ``{"c": <one of SIX, or "grey" when no note has a tag>, "k": <strength
    in percent>}``. The colour that weighs most among the notes' tags wins, each tag weighing the
    words of the note it is in (one at least); of two that weigh the same, the one that came first.
    The rule of the ``days`` plugin, copied: ``tests/fixtures/day-colours.json`` holds its cases."""
    if not notes:
        return None
    found = {}
    for note in notes:
        for tag in note["tags"]:
            colour = tag_colour(tag)
            found[colour] = found.get(colour, 0) + max(note["words"], 1)
    colour = max(found, key=found.get) if found else "grey"  # max keeps the first of a tie
    return {"c": colour, "k": strength(sum(note["words"] for note in notes))}


def _lived_on(row, created):
    """The day a note belongs to: its page's day for a page of the day, else the day it was made."""
    day = (row.get("props") or {}).get("day_page")
    if isinstance(day, str) and DAY.match(day):
        try:
            return date.fromisoformat(day)
        except ValueError:
            pass
    return created


def _what_it_holds(row):
    texts = [row.get("title") or ""]
    texts += [b["text"] for b in _blocks(row) if isinstance(b.get("text"), str)]
    tags = [t[:200] for t in (row.get("props") or {}).get("tags") or [] if isinstance(t, str)]
    return {"words": sum(len(WORD.findall(text)) for text in texts), "tags": tags[:50],
            "title": _named(row)}  # fmt: skip


def _named(row):
    """The line that names a note in a tooltip: :func:`_first_line` without its tags."""
    line = _first_line(row)
    return " ".join(TAGGED.sub(" ", line).split()) or line


def _span(monday):
    """``7 – 13 Dec``, or ``28 Dec – 3 Jan`` for a week across two months."""
    sunday = monday + timedelta(days=6)
    if monday.month == sunday.month:
        return f"{monday.day} – {sunday.day} {MONTHS[sunday.month - 1]}"
    return f"{monday.day} {MONTHS[monday.month - 1]} – {sunday.day} {MONTHS[sunday.month - 1]}"


def week_in_colour(ctx, week):
    """The widget's data: the whole week as seven cells, Monday to Sunday. A day to come has no
    colour and is drawn ahead; a day gone has its colour, a ``page`` when it has its page of the
    day, ``due`` when something is left to write on it, and ``says`` what its tooltip says."""
    monday, today = week["monday"], week["today"]
    due = {}
    for item, day in week["due"]:
        due.setdefault(day.isoformat(), (item["title"] or "").strip()[:LINE_MAX])
    cells = []
    for n in range(7):
        day = monday + timedelta(days=n)
        iso, name = day.isoformat(), f"{DAY_NAMES[n]} {day.day}"
        said = f"{DAY_NAMES[n]} {day.day} {MONTHS[day.month - 1]}"
        if day > today:
            cells.append({"day": iso, "name": name, "ahead": True, "says": said})
            continue
        notes = week["written"].get(iso, [])
        page = ctx.day_page(iso)
        named = _named(page) if page and (page.get("title") or _blocks(page)) else None
        named = named or (notes[0]["title"] if notes else None) or due.get(iso) or None
        bits = [named] if named else []
        bits += [*(["Page of the day"] if page else []), *(["To write"] if iso in due else [])]
        cells.append({
            "day": iso, "name": name, "colour": day_colour(notes), "page": bool(page),
            "due": iso in due, "today": day == today,
            "says": " · ".join([said, *(bits or ["Nothing written"])]),
        })  # fmt: skip
    return {"name": "This week", "aside": _span(monday), "days": cells}


def open_day(ctx, payload):
    """A pressed day: ``{"open": <its page>}``, or Notes on that day; a day to come, nothing."""
    day = payload.get("day") if isinstance(payload, dict) else None
    if not isinstance(day, str) or not DAY.match(day):
        return {"done": "That day is not one"}
    try:
        if date.fromisoformat(day) > ctx.at.astimezone(ctx.policy.timezone).date():
            return {"done": "That day has not come yet"}
    except ValueError:
        return {"done": "That day is not one"}
    page = ctx.day_page(day)
    return {"open": page["id"]} if page else {"open": "day", "day": day}
