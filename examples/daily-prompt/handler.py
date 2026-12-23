"""A journal at the top of Home (DESIGN §3.1): up to three questions a day, every answer in one
note of that day. Nothing here waits for a model: the assistant prepares some of the questions
beforehand (``prompt.md``), and with none of those the ones made here are asked.

**Asking.** Three crons (evening, morning, midday; the owner moves each under Schedule) and the
``ask`` command publish one question in slot ``headline``. ``times`` says which crons ask. A
question stays until the next one replaces it, or for ``hours_open`` hours if that is sooner; a
day after it was asked it goes in any case. The evening is the manifest's first cron because the
owner's own times are kept by position, and it was the only one before 0.3.0.

**Choosing** is :func:`choose`, over candidates in order of preference: the owner's notes
(:func:`gather` looks for them on each cron and keeps their ids for the day's buttons), then their
own questions, else the built-in ones for the part of the day.

**Preparing.** One more cron, before the morning's, is the only trigger whose run goes on to
``prompt.md``. :func:`prepare` decides what the model sees (``prepare`` off: nothing, and no run)
and keeps which notes those were (``given``); the model writes questions about them in
``prepared``, the one collection it may write. A note can hold instructions, so what comes back is
checked when it is about to be asked (:func:`prepared`) and dropped without a word if it fails.

**Answering.** ``save`` puts the answer in the note of the owner's day (collection ``days``), each
as a block of its own, and ends the note with links to what else they wrote that day. The note is
the owner's to change: every write starts from what is stored then, and nothing in it is replaced
but the links block, and only while it is as this plugin wrote it. A day's note that was archived
or deleted is left alone and the answer starts a new one. An answer that cannot be kept raises, so
the app that sent it still has the words.
"""

import hashlib
import re
from datetime import UTC, date, datetime, time, timedelta

from glueos.mcp_tools import ToolError

ID = "daily-prompt"
SLOT = "headline"
SURFACE = f"plugin:{ID}:headline"
OLD_SURFACE = f"plugin:{ID}:today"  # the line under the greeting, before 0.3.0
TAG = "journal"
BECAME = {"asked": "left unanswered", "answered": "answered", "skipped": "skipped"}

EVENING, MORNING, MIDDAY = "0 20 * * *", "0 8 * * *", "0 13 * * *"  # the manifest's crons
PREPARE = "15 7 * * *"  # the last one: after quiet hours (22:00 to 07:00 unless changed)
TIMES = {
    "Morning, midday and evening": (MORNING, MIDDAY, EVENING),
    "Morning and evening": (MORNING, EVENING),
    "Evening only": (EVENING,),
}
OPEN_MAX = timedelta(hours=24)  # with no next question to replace it
ASIDE = timedelta(minutes=10)
ANSWER_MAX = 2000  # what the field takes
LINE_MAX = 140

NOTE_REST = timedelta(days=60)  # before a note is asked about again
QUESTION_REST = timedelta(days=30)  # before a question is asked again, while others are left
SKIP_REST = timedelta(days=60)  # a subject skipped twice
HISTORY = timedelta(days=130)  # how long a question asked is remembered

PAGE = 200  # rows a call reads
PAST_PAGES = 10  # pages read, at most, looking for the notes of one past day
OPEN_DAYS = 90  # how old a question left in a note may be
RETURN_DAYS, RETURNS = 30, 3  # come back to on three days of the last thirty
WORTH = 25  # characters a note of a past day needs to be worth asking about
LINKS_MAX = 50

# what the model is given: at most 25 notes of some 700 characters each
RECENT_DAYS, RECENT_MAX, OLDER_MAX = 14, 20, 5
TITLE_MAX, TEXT_MAX = 100, 600
FEW = 3  # with fewer notes than this there is nothing to prepare from
ASKED_MAX = 15
PREPARED_MAX = 4
TRIES = 8  # writes tried while the note keeps changing

# (subject, question) for each part of the day, as Home counts them, and for any
BUILT_IN = {
    "morning": (
        ("noticing", "What was the first thing you noticed today?"),
        ("curiosity", "What are you curious to find out today?"),
        ("ideas", "Which idea has followed you into this morning?"),
        ("people", "Who would you like to hear from today?"),
        ("plans", "What are you looking forward to today?"),
        ("places", "Where would you go this morning if you could go anywhere?"),
        ("noticing", "What does this morning sound like?"),
        ("plans", "What could you leave open today?"),
    ),
    "afternoon": (
        ("noticing", "What has caught your eye today?"),
        ("people", "Who did you talk to today, and about what?"),
        ("curiosity", "What question came up today?"),
        ("ideas", "Which idea would you like to turn over for a minute?"),
        ("food", "What did you eat today that you would have again?"),
        ("places", "What is around you right now?"),
        ("change", "What turned out differently from what you expected?"),
        ("reading", "What have you read or heard today that stuck?"),
    ),
    "evening": (
        ("joy", "What made you laugh today?"),
        ("learning", "What did you learn today?"),
        ("people", "Who was on your mind today?"),
        ("change", "What was different about today?"),
        ("noticing", "Which small thing from today would you like to keep?"),
        ("food", "What was the best thing you ate today?"),
        ("ideas", "What are you still turning over?"),
        ("plans", "What would you do again tomorrow?"),
    ),
    "any": (
        ("curiosity", "What would you like to know more about?"),
        ("ideas", "What do two things you like have in common?"),
        ("reading", "Which book, film or song would you tell a friend about?"),
        ("places", "Which place do you keep thinking about?"),
        ("people", "What did someone say lately that you still hear?"),
        ("change", "What do you see differently from a year ago?"),
        ("joy", "What has been more fun than you expected?"),
        ("learning", "What would you like to be able to explain well?"),
    ),
}


class NotKept(Exception):
    """An answer that could not be saved: the press fails, so the app keeps its words."""

    for_owner = True


def handle(ctx, trigger, payload):
    kind = trigger["type"]
    if kind == "cron":
        if trigger["expr"] == PREPARE:
            return prepare(ctx)
        return ask(ctx, look=True) if trigger["expr"] in read_times(ctx.config) else None
    if kind == "later":
        return close_day(ctx, payload)
    if kind == "on_enabled":
        # The line of before 0.3.0 is in a slot this version may not touch: publishing its id in
        # ours moves it here, where it can be taken down. The run announces only that it is gone.
        ctx.publish_surface(SLOT, aside("Moved."), surface_id=OLD_SURFACE, expires_at=iso(ctx.at))
        ctx.remove_surface(OLD_SURFACE)
        return None
    if kind == "on_disabled":
        ctx.remove_surface(SURFACE)  # its buttons would answer nothing
        return None
    return {"ask": press_ask, "save": save, "another": another, "skip": skip, "source": source}[
        trigger["id"]
    ](ctx, payload)


# --- asking ---


def ask(ctx, look=False, instead_of=None):
    """Publish a question, in place of the one there; None when there is none to ask."""
    hours = read_hours(ctx.config)
    read_questions(ctx.config)  # a bad setting fails before anything is written
    read_prepare(ctx.config)
    if look:
        gather(ctx)
    asked = [r.data for r in history(ctx)]
    picked = choose(candidates(ctx, asked), asked, ctx.at, instead_of)
    if picked is None:
        return None
    expires = iso(ctx.at + min(OPEN_MAX, timedelta(hours=hours) if hours else OPEN_MAX))
    record = {"at": iso(ctx.at), "question": picked["question"], "subjects": picked["subjects"],
              "state": "asked"}  # fmt: skip
    if picked.get("note_id"):
        record["note_id"] = picked["note_id"]
    row = ctx.put_record("asked", record)
    ctx.publish_surface(
        SLOT, question_card(row.id, picked), surface_id=SURFACE,
        data_model={"answer": ""}, expires_at=expires,
    )  # fmt: skip
    return {"question": picked["question"], "expires_at": expires}


def press_ask(ctx, payload):
    return ask(ctx) or {"done": "There is no question to ask right now"}


def another(ctx, payload):
    current = _asked(ctx, payload)
    done = ask(ctx, instead_of=current.data["question"] if current else None)
    return done or {"done": "There is no other question right now"}


def skip(ctx, payload):
    """Remove the question and remember it was skipped; one replaced since leaves the new one."""
    current = _asked(ctx, payload)
    if current is not None and current.data["state"] == "asked":
        ctx.put_record("asked", {**current.data, "state": "skipped"}, record_id=current.id)
    if current is None or current.id == history(ctx)[0].id:
        ctx.remove_surface(SURFACE)
    return {}


def source(ctx, payload):
    """Open the note a question came from, or the day's journal from the aside."""
    note = _read(ctx, payload.get("note"))
    if note is None or note["archived_at"]:
        return {"done": "That note is no longer here"}
    return {"open": note["id"]}


def choose(candidates, asked, at, instead_of=None):
    """The question to ask, of ``candidates`` in order of preference: ``{"question", "subjects"}``
    and, about a note, ``"note_id"`` and ``"label"``. ``asked`` is what was asked before (the
    ``asked`` collection's data). The first one not asked in 30 days, whose note was not asked
    about in 60 and with no subject skipped twice; with none left, the one of no note asked longest
    ago. Never ``instead_of``, the question on screen."""
    tired, resting = rests(asked, at)
    last, again = {}, []
    for one in asked:
        when = datetime.fromisoformat(one["at"])
        last[one["question"]] = max(when, last.get(one["question"], when))
    for one in candidates:
        if one["question"] == instead_of or tired.intersection(one["subjects"]):
            continue
        before = last.get(one["question"])
        if one.get("note_id"):
            if one["note_id"] in resting:
                continue
            return one
        if before is None or at - before >= QUESTION_REST:
            return one
        again.append((before, one))
    return min(again, key=lambda pair: pair[0])[1] if again else None


def rests(asked, at):
    """What not to ask about at ``at``: the subjects skipped twice, and the notes asked about."""
    notes, skips = set(), {}
    for one in asked:
        when = datetime.fromisoformat(one["at"])
        if one.get("note_id") and at - when < NOTE_REST:
            notes.add(one["note_id"])
        if one["state"] == "skipped":
            for subject in one["subjects"]:
                skips.setdefault(subject, []).append(when)
    tired = {s for s, whens in skips.items() if len(whens) > 1 and at - max(whens) < SKIP_REST}
    return tired, notes


def candidates(ctx, asked):
    """What the assistant prepared, then what is made here from the owner's notes, then their own
    questions, else the built-in ones."""
    for question, note in prepared(ctx, asked):
        yield _from(note, question)
    for found in pool(ctx):
        note = _read_own(ctx, found["id"])  # as it is now: changed, archived or removed since
        if note is not None and (question := about(found["why"], note)):
            yield _from(note, question)
    own = read_questions(ctx.config)
    for question in own:
        yield {"question": question, "subjects": [f"question:{question}"]}
    if not own:
        part = part_of_day(ctx.at.astimezone(ctx.policy.timezone).hour)
        for subject, question in BUILT_IN[part] + BUILT_IN["any"]:
            yield {"question": question, "subjects": [f"about:{subject}"]}


def _from(note, question):
    return {"question": question, "note_id": note["id"], "label": name(note, 80),
            "subjects": _subjects(note)}  # fmt: skip


def _subjects(note):
    tags = (note["props"] or {}).get("tags") or []  # those in its field and its words
    return [f"note:{note['id']}", *(f"tag:{t}" for t in tags)]


def part_of_day(hour):
    """Home's own parts (``homeLayout.ts``), so the question suits the greeting it stands for."""
    return "morning" if 5 <= hour < 12 else "afternoon" if 12 <= hour < 18 else "evening"


def about(why, note):
    """The question about ``note``, its words only ever quoted, so any language fits; else None."""
    called = name(note, 60)
    if not called:
        return None
    if why == "year":
        return f"A year ago today you wrote “{called}”. How does it read now?"
    if why == "month":
        return f"A month ago today you wrote “{called}”. What has moved since?"
    if why == "returns":
        return f"You keep coming back to “{called}”. What draws you there?"
    left = left_open(note)
    if left is None:
        return None
    if len(left) <= 80:
        return f"“{left}” Any closer to an answer?"
    return f"You left a question open in “{called}”. Any closer to an answer?"


# --- what the assistant prepares ---


def prepare(ctx):
    """All that ``prompt.md`` sees, None (no model run) with the setting off or with too few notes:
    the owner's notes of the last days, a few older ones of :func:`pool`, and the last questions
    with what became of each. No tired subject, and no note :func:`choose` would let rest."""
    for row in _pages(ctx, "prepared", 5):
        ctx.delete_record("prepared", row.id)  # of another day
    if not read_prepare(ctx.config):
        return None
    asked = [r.data for r in history(ctx)]
    tired, resting = rests(asked, ctx.at)
    today = _today(ctx)
    since = today - timedelta(days=RECENT_DAYS)

    def usable(note):
        return (note is not None and note["id"] not in resting and len(_words(note)) >= WORTH
                and not tired.intersection(_subjects(note)))  # fmt: skip

    recent = []
    for row in reversed(ctx.list_objects(limit=PAGE)):  # changed last first
        note = _owned(ctx, row)
        if usable(note) and _day(ctx, note["created_at"]) >= since:
            recent.append(note)
            if len(recent) == RECENT_MAX:
                break
    found = (_read_own(ctx, i) for i in dict.fromkeys(f["id"] for f in pool(ctx)))
    older = [n for n in found if usable(n) and _day(ctx, n["created_at"]) < since][:OLDER_MAX]
    given = recent + older
    if len(given) < FEW:
        return None
    ctx.put_record("given", {"day": today.isoformat(), "notes": [n["id"] for n in given]},
                   record_id=f"{ID}:given")  # fmt: skip
    parts = {MORNING: "morning", MIDDAY: "afternoon", EVENING: "evening"}
    return {
        "day": today.isoformat(),
        "parts": [parts[expr] for expr in read_times(ctx.config)],
        "notes": [
            {"id": n["id"], "day": _day(ctx, n["created_at"]).isoformat(),
             "title": name({**n, "blocks": None}, TITLE_MAX),
             "text": _cut("\n".join(_lines(n)), TEXT_MAX)}
            for n in given
        ],
        "asked": [{"question": one["question"], "became": BECAME[one["state"]]}
                  for one in asked[:ASKED_MAX]
                  if not tired.intersection(one["subjects"])
                  and ("note_id" not in one or _read_own(ctx, one["note_id"]))],
    }  # fmt: skip


def prepared(ctx, asked):
    """The questions prepared for today that may be asked now, as ``(question, note)``: those for
    this part of the day, then those for any. The records are a model's, so each is held to what
    :func:`prepare` kept and to the note as it is now; one that fails is left out."""
    given = ctx.query_records("given", limit=1)
    today = _today(ctx).isoformat()
    if not read_prepare(ctx.config) or not given or given[0].data["day"] != today:
        return
    before = {_plain(one["question"]) for one in asked}
    found = {}
    for row in reversed(_pages(ctx, "prepared", 1)):  # as they were written, one for each note
        one = row.data
        if one["day"] != today or one["note_id"] not in given[0].data["notes"]:
            continue
        question, note = one_question(one["question"]), _read_own(ctx, one["note_id"])
        if question is None or note is None:
            continue
        # its title alone, or little more, would say twice what stands under the question
        title = _plain(name(note, LINE_MAX))
        if title in _plain(question) and len(_plain(question).replace(title, "", 1)) < 12:
            continue
        found.setdefault(note["id"], (one["part"], question, note))
    now = part_of_day(ctx.at.astimezone(ctx.policy.timezone).hour)
    kept = list(found.values())[:PREPARED_MAX]
    for part in (now, "any"):
        for its, question, note in kept:
            if its == part and _plain(question) not in before:
                yield question, note


def one_question(text):
    """``text`` on one line when it is a single question in plain words, else None."""
    text = " ".join(text.split())
    if not text.endswith(("?", "？", "؟")) or len(text) > LINE_MAX:
        return None
    if not all(c.isprintable() or c in "\u200c\u200d" for c in text):  # joiners some scripts need
        return None
    if re.search(r"[*_`~#<>\[\]|\\]|://|\bwww\.|\S@\S|\b[\w-]+\.[a-z]{2,}\b", text):
        return None  # marks, or an address
    ends = re.finditer(r"[.!?؟][\"'”’»)]*\s+", text)  # what goes on in lower case is still the same
    if re.search(r"[。！？].", text) or any(not text[m.end()].islower() for m in ends):
        return None
    return text


def _plain(words):
    """Words to compare: no case, no marks."""
    return " ".join(re.findall(r"\w+", words.casefold()))


# --- the owner's notes ---


def pool(ctx):
    """The notes found for today; looked for now when no cron has run yet today."""
    kept = ctx.query_records("pool", limit=1)
    if kept and kept[0].data["day"] == _today(ctx).isoformat():
        return kept[0].data["notes"]
    return gather(ctx)


def gather(ctx):
    """Look for notes worth asking about: some written this day a year and a month ago, those that
    end in a question and those come back to. Reads the newest page and, for each past day, at
    most ``PAST_PAGES`` pages, so its cost has a ceiling however many notes there are."""
    today = _today(ctx)
    found = []
    for why, day in (("year", _years_ago(today)), ("month", _month_ago(today))):
        past = written_on(ctx, day) if day else []
        worth = [n for n in past if len(_words(n)) >= WORTH]
        worth.sort(key=lambda n: len(_words(n)), reverse=True)
        found += [{"id": n["id"], "why": why} for n in worth[:3]]
    newest = [n for r in ctx.list_objects(limit=PAGE) if (n := _owned(ctx, r))]
    oldest = today - timedelta(days=OPEN_DAYS)
    open_ones = [n for n in reversed(newest)
                 if oldest <= _day(ctx, n["updated_at"]) < today and left_open(n)]  # fmt: skip
    found += [{"id": n["id"], "why": "open"} for n in open_ones[:20]]
    found += [{"id": note_id, "why": "returns"} for note_id in come_back_to(ctx, newest)]
    turns = {}  # the best of each kind first, so that a day's questions differ
    for one in found:
        one["turn"] = turns[one["why"]] = turns.get(one["why"], -1) + 1
    found = [{"id": f["id"], "why": f["why"]} for f in sorted(found, key=lambda f: f["turn"])]
    ctx.put_record("pool", {"day": today.isoformat(), "notes": found}, record_id=f"{ID}:pool")
    return found


def written_on(ctx, day):
    """The owner's notes made on ``day``. Rows come by last change, so those untouched since are
    first; a later one is read only when its id, which starts with when it was made, says so."""
    start, end = _bounds(ctx, day)
    first, last = _ulid(start), _ulid(end)
    after, found = (iso_ms(start), ""), []
    for _ in range(PAST_PAGES):
        rows = ctx.list_objects(after=after, limit=PAGE)
        for row in rows:
            if row["updated_at"] >= iso_ms(end) and not first <= row["id"][:10] <= last:
                continue
            note = _owned(ctx, row)
            if note is not None and _day(ctx, note["created_at"]) == day:
                found.append(note)
        if len(rows) < PAGE:
            break
        after = (rows[-1]["updated_at"], rows[-1]["id"])
    return found


def come_back_to(ctx, newest):
    """The notes changed on ``RETURNS`` days of the last ``RETURN_DAYS``, after the day they were
    made. A note says only when it last changed, so each look keeps that day (``returns``)."""
    since = (_today(ctx) - timedelta(days=RETURN_DAYS)).isoformat()
    kept = {r.data["note_id"]: r for r in _pages(ctx, "returns", 3)}
    days = {note_id: r.data["days"] for note_id, r in kept.items()}
    for note in newest:
        day = _day(ctx, note["updated_at"]).isoformat()
        before = days.get(note["id"], [])
        made = _day(ctx, note["created_at"]).isoformat()
        if day > max(made, since) and day not in before:
            days[note["id"]] = [d for d in before if d > since] + [day]
            ctx.put_record("returns", {"note_id": note["id"], "days": days[note["id"]]},
                           record_id=f"{ID}:returns:{note['id']}")  # fmt: skip
    for note_id, row in kept.items():
        if max(days[note_id], default="") <= since:
            ctx.delete_record("returns", row.id)
    often = [i for i, seen in days.items() if sum(d > since for d in seen) >= RETURNS]
    return sorted(often, key=lambda i: (-len(days[i]), i))[:10]


def _read(ctx, object_id):
    return ctx.get_object(object_id) if isinstance(object_id, str) and object_id else None


def _read_own(ctx, object_id):
    """The note when it is there and the owner's to be asked about, else None."""
    note = _read(ctx, object_id)
    return note if note is not None and _owners(note) else None


def _owned(ctx, row):
    """The same of a light row, which says of most others that they are not."""
    if row["created_by"] != "human" or row["kind"] != "note":
        return None
    return _read_own(ctx, row["id"])


def _owners(note):
    """A note the owner wrote: not archived, a plugin's, a conversation, a reminder or a to-do."""
    props = note["props"] or {}
    apart = any(k in props for k in ("harness_conversation", "reminder_only", "Done"))
    return (note["created_by"] == "human" and note["kind"] == "note"
            and not note["archived_at"] and not apart)  # fmt: skip


def _blocks(note):
    found = note["blocks"].get("blocks") if isinstance(note["blocks"], dict) else None
    return [b for b in found or [] if isinstance(b, dict)]


def _lines(note):
    """The lines of a note's text as plain words: no marks, a link as its label, no tag lines."""
    lines = []
    for block in _blocks(note):
        if block.get("type") == "markdown" and isinstance(block.get("text"), str):
            for line in block["text"].splitlines():
                line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
                line = re.sub(r"^\s*(?:(?:[#>]+|[-*+]|\d+[.)])\s+)*(?:\[[ xX]\]\s+)?", "", line)
                line = " ".join(re.sub(r"[*`~\\]|(?<!\w)_+|_+(?!\w)", "", line).split())
                if line and not all(w.startswith("#") for w in line.split()):
                    lines.append(line)
    return lines


def _words(note):
    return " ".join([note["title"] or "", *_lines(note)]).strip()


def name(note, longest):
    """What to call a note: its title, else its first line, cut at a word; "" with no words."""
    title = " ".join((note["title"] or "").split())
    words = title or next(iter(_lines(note)), "")
    return _cut(words.replace("“", "‘").replace("”", "’"), longest)  # it is quoted


def _cut(words, longest):
    if len(words) <= longest:
        return words
    cut = words[: longest - 1]
    at = cut.rfind(" ")
    return (cut[:at] if at > longest // 2 else cut).rstrip(" ,;:.-") + "…"


def left_open(note):
    """The question a note ends in (its last sentence, or its title with no text), else None."""
    lines = _lines(note) or [" ".join((note["title"] or "").split())]
    said = re.split(r"(?<=[.!?…。！？؟])\s+", lines[-1])[-1].strip(" \"'“”«»()")
    if not said.endswith(("?", "？", "؟")) or "://" in said or len(said) < 8:
        return None
    return said.replace("“", "‘").replace("”", "’")


# --- the note of the day ---


def save(ctx, payload):
    """Keep the answer in the day's note, then say so in place of the question. The same words sent
    twice for one question are kept once; other words for it are kept beside them."""
    text = payload.get("answer")
    if not isinstance(text, str):
        raise NotKept("The answer had no text, so nothing was kept")
    text = text.strip()
    if not text:
        return {"done": "Write a line first", "saved": False}
    asked = _asked(ctx, payload)
    if asked is None:
        raise NotKept("That question is no longer here, so your answer was not kept")
    sent = hashlib.sha256(text.encode()).hexdigest()[:12]
    if sent in asked.data.get("kept", []):
        return {"saved": True}
    day = _today(ctx)
    # first, as it is what could still fail once the words are in the note
    ended = datetime.combine(day + timedelta(days=1), time(0, 5), tzinfo=ctx.policy.timezone)
    ctx.run_later(f"day:{day}", {"day": day.isoformat()}, at=iso(ended.astimezone(UTC)))
    came_from = _read(ctx, asked.data.get("note_id"))
    parts = [f"## {_escaped(asked.data['question'])}", text]
    if came_from is not None:
        parts.insert(1, f"From {_link(came_from)}")
    block = {"id": f"answer-{asked.id}-{sent}", "type": "markdown", "text": "\n\n".join(parts)}
    note_id = keep(ctx, day, block)
    kept = {**asked.data, "state": "answered", "kept": [*asked.data.get("kept", []), sent]}
    ctx.put_record("asked", kept, record_id=asked.id)
    ctx.publish_surface(
        SLOT, aside("Kept in today's journal.", note_id), surface_id=SURFACE,
        expires_at=iso(ctx.at + ASIDE),
    )  # fmt: skip
    return {"saved": True, "note": note_id}


def keep(ctx, day, block):
    """Put ``block`` in the note of ``day``, made now if there is none; the note's id."""
    wrote = day_notes(ctx, day)
    spare = None  # a note made here while another press was making the day's
    for _ in range(TRIES):
        row = _journal(ctx, day)
        if row is None:
            blocks, links = with_links([block], wrote, {"id": "", "text": "", "skip": []})
            title = f"{day:%A} {day.day} {day:%B} {day.year}"
            made = ctx.create_object("note", title=title, fields={"Tags": [TAG]},
                                     blocks={"version": 1, "blocks": blocks})  # fmt: skip
            data = {"day": day.isoformat(), "note_id": made["id"], "links": links}
            mine = ctx.put_record("days", data)
            row = _journal(ctx, day)
            if row is not None and row.id == mine.id:
                return made["id"]
            spare = mine
            continue
        if add(ctx, row, block, wrote):
            if spare is not None and spare.id != row.id:
                ctx.delete_record("days", spare.id)
                ctx.delete_object(spare.data["note_id"])
            return row.data["note_id"]
    raise NotKept("The day's note kept changing, so your answer was not kept: try again")


def add(ctx, row, block, wrote):
    """Write the note of ``row`` with ``block`` (None: none) and its links brought up to date;
    False when it changed since it was read, to start again from what is stored."""
    note = ctx.get_object(row.data["note_id"])
    if note is None or note["archived_at"]:
        return False
    before = _blocks(note)
    if block is not None and any(b.get("id") == block["id"] for b in before):
        return True  # the same press, twice
    links = row.data["links"]
    blocks, now = with_links(before, wrote, links, block)
    if blocks != before:
        doc = note["blocks"] if isinstance(note["blocks"], dict) else {"version": 1}
        try:
            ctx.update_blocks(note["id"], {**doc, "blocks": blocks}, note["updated_at"])
        except ToolError:
            stored = ctx.get_object(note["id"])
            if stored is not None and stored["updated_at"] == note["updated_at"]:
                raise  # refused for another reason
            return False
    if now != links:
        ctx.put_record("days", {**row.data, "links": now}, record_id=row.id)
    return True


def with_links(blocks, wrote, links, block=None):
    """``blocks``, then ``block``, then one block of links to ``wrote``; and what to remember of it.
    A links block that is no longer as it was written is the owner's: it stays, or stays away, and
    what it linked is not linked again."""
    mine = [b for b in blocks if b.get("id") == links["id"] and b.get("text") == links["text"]]
    skip = links["skip"]
    if links["text"] and not mine:
        skip = [*skip, *re.findall(r"\]\(#/o/([^)]+)\)", links["text"])]
    out = [b for b in blocks if b not in mine] + ([block] if block else [])
    rows = [f"- {_link(n)}" for n in wrote if n["id"] not in skip]
    if not rows:
        return out, {"id": "", "text": "", "skip": skip}
    text = "## Also that day\n\n" + "\n".join(rows)
    taken = {b.get("id") for b in out}
    free = (f"links-{n}" for n in range(1, len(taken) + 2))
    block_id = next(i for i in free if i not in taken)
    out.append({"id": block_id, "type": "markdown", "text": text})
    return out, {"id": block_id, "text": text, "skip": skip}


def close_day(ctx, payload):
    """Once the day is over: the links to what was written after its last answer."""
    day = date.fromisoformat(payload["day"])
    if _today(ctx) <= day:
        return None
    wrote = day_notes(ctx, day)
    for _ in range(TRIES):
        row = _journal(ctx, day)
        if row is None or add(ctx, row, None, wrote):
            return None
    return None


def day_notes(ctx, day):
    """The owner's notes made on ``day``, oldest first, as the timeline shows them (what a list
    keeps off it is left out), among the ``PAGE`` changed last."""
    start = iso_ms(_bounds(ctx, day)[0])
    rows = [r for r in ctx.list_objects(limit=PAGE) if r["updated_at"] >= start]
    notes = [n for r in rows if (n := _owned(ctx, r)) and _day(ctx, n["created_at"]) == day]
    return sorted(notes, key=lambda n: (n["created_at"], n["id"]))[:LINKS_MAX]


def _journal(ctx, day):
    """The record of ``day``'s note: the first made, when two presses made one each. One whose note
    is archived or gone is forgotten, so that the next answer starts another."""
    live = []
    for row in ctx.query_records("days", limit=PAGE):
        if row.data["day"] != day.isoformat():
            continue
        note = ctx.get_object(row.data["note_id"])
        if note is None or note["archived_at"]:
            ctx.delete_record("days", row.id)
        else:
            live.append(row)
    return min(live, key=lambda r: (r.updated_at, r.id), default=None)


def _escaped(words):
    """Words as they read: no mark of theirs makes a link, a tag or emphasis in the journal."""
    return re.sub(r"([\\\[\]#*_`<])", r"\\\1", words)


def _link(note):
    """A link to a note as the editor writes one."""
    kinds = {b.get("type") for b in _blocks(note)}
    bare = "A voice note" if "audio" in kinds else "A photo" if "image" in kinds else "A note"
    return f"[{_escaped(name(note, 80) or bare)}](#/o/{note['id']})"


# --- what it says ---


def question_card(asked_id, picked):
    this = {"ask": asked_id}
    children = ["line", "answer", "save", "another", "skip"]
    components = [
        {"id": "line", "component": "Text", "text": picked["question"]},
        {"id": "answer", "component": "TextField", "label": "Your answer",
         "placeholder": "A line is enough", "value": {"@path": "/answer"},
         "variant": "longText", "maxLength": ANSWER_MAX},
        *button("save", "Save", "save", {**this, "answer": {"@path": "/answer"}}, "primary"),
        *button("another", "Another question", "another", this),
        *button("skip", "Skip", "skip", this),
    ]  # fmt: skip
    if picked.get("note_id"):
        children.insert(1, "from")
        components += link_button("from", picked["label"], picked["note_id"])
    return [{"id": "root", "component": "Column", "children": children}, *components]


def aside(words, note_id=None):
    line = {"id": "aside", "component": "Text", "variant": "caption", "text": words}
    if note_id is None:
        return [{"id": "root", "component": "Column", "children": ["aside"]}, line]
    return [
        {"id": "root", "component": "Column", "children": ["aside", "open", "more"]},
        line,
        *link_button("open", "Open", note_id),
        *button("more", "One more", "ask", {}),
    ]


def link_button(component_id, label, note_id):
    pressed, words = button(component_id, label, "source", {"note": note_id})
    return [pressed, {**words, "variant": "caption"}]


def button(component_id, label, action, context, variant=None):
    event = {"name": f"{ID}.{action}", "context": context}
    pressed = {"id": component_id, "component": "Button", "child": f"{component_id}_label",
               "action": {"event": event}}  # fmt: skip
    if variant:
        pressed["variant"] = variant
    return [pressed, {"id": f"{component_id}_label", "component": "Text", "text": label}]


# --- records, settings, time ---


def _pages(ctx, collection, pages):
    rows, after = [], None
    for _ in range(pages):
        page = ctx.query_page(collection, after=after, limit=PAGE)
        rows += page["records"]
        after = page["next_after"]
        if not page["has_more"]:
            break
    return rows


def history(ctx):
    """The questions asked, newest first; those past ``HISTORY`` are forgotten."""
    kept = []
    for row in _pages(ctx, "asked", 5):
        if ctx.at - datetime.fromisoformat(row.data["at"]) > HISTORY:
            ctx.delete_record("asked", row.id)
        else:
            kept.append(row)
    return sorted(kept, key=lambda r: (r.data["at"], r.id), reverse=True)


def _asked(ctx, payload):
    """The question a button belongs to (its context comes from a client: checked here)."""
    return next((r for r in history(ctx) if r.id == payload.get("ask")), None)


def read_times(config):
    times = config.get("times", "Morning, midday and evening")
    if times not in TIMES:
        raise ValueError(f"config times must be one of {', '.join(TIMES)}")
    return TIMES[times]


def read_questions(config):
    """The owner's questions (``|``-separated), none for the built-in ones; one too long raises."""
    raw = config.get("questions") or ""
    if not isinstance(raw, str):
        raise ValueError("config questions must be text")
    found = [" ".join(q.split()) for q in raw.split("|") if q.strip()]
    if any(len(q) > LINE_MAX for q in found):
        raise ValueError(f"each question must be at most {LINE_MAX} characters")
    return tuple(dict.fromkeys(found))


def read_prepare(config):
    """Whether the assistant may read notes to prepare questions; yes unless the owner said no."""
    prepare = config.get("prepare", True)
    if not isinstance(prepare, bool):
        raise ValueError("config prepare must be true or false")
    return prepare


def read_hours(config):
    """``hours_open``, None when left empty: a question then stays until the next one."""
    hours = config.get("hours_open")
    if hours is None:
        return None
    if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 24:
        raise ValueError("config hours_open must be a whole number from 1 to 24")
    return hours


def _today(ctx):
    return ctx.at.astimezone(ctx.policy.timezone).date()  # the owner's day (GLUEOS_TIMEZONE)


def _day(ctx, stamp):
    return datetime.fromisoformat(stamp).astimezone(ctx.policy.timezone).date()


def _bounds(ctx, day):
    """When ``day`` starts and ends for the owner, 23 or 25 hours apart at a clock change."""
    tz = ctx.policy.timezone
    return tuple(datetime.combine(d, time(0), tzinfo=tz).astimezone(UTC)
                 for d in (day, day + timedelta(days=1)))  # fmt: skip


def _years_ago(day):
    return None if (day.month, day.day) == (2, 29) else day.replace(year=day.year - 1)


def _month_ago(day):
    """The same day of the month before, None when that month has no such day."""
    last = day.replace(day=1) - timedelta(days=1)
    return last.replace(day=day.day) if day.day <= last.day else None


def _ulid(moment):
    """The ten characters an id made at ``moment`` starts with."""
    left, out = int(moment.timestamp() * 1000), ""
    for _ in range(10):
        left, digit = divmod(left, 32)
        out = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"[digit] + out
    return out


def iso(at):
    return at.isoformat().replace("+00:00", "Z")


def iso_ms(at):
    """As ``created_at`` and ``updated_at`` are stored, to compare with them."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
