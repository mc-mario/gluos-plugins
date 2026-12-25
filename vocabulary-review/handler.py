"""Deterministic half of vocabulary review: pick the notes to read, and keep the cards in order.

Zero model calls. Each run walks the objects saved or changed since this plugin's ``cursor``
record, oldest first:

- A note written by the person (``created_by == "human"``) is a source. At most ``BATCH`` go to
  ``prompt.md``, as ids and titles only: the model reads them with ``get_object`` and, for each
  new word, claims the word's ``words`` record (``expect: null``, refused for a known word), then
  creates one card object and points the record at it.
- A card this plugin created (from an earlier run) is checked here, never by the model. The
  ``cards`` collection (one record per word, written only by this handler, first card wins) says
  which card is *the* card for a word. A new word's card is registered there and put on the
  elastic pulse while there is room; a second card for a known word, a card no ``words`` record
  names, and a card past the caps are taken off the pulse (the object stays; nothing is deleted).
  So even a model that ignores the list of known words cannot bring a word back twice.
- Anything else (other plugins' objects, core objects) is skipped.

A word claimed without a card (the run stopped between the claim and the card) is freed after
``CLAIM_TTL``: the handler deletes that ``words`` record before it lists ``known_words`` (#394).

Caps (see issue #264: plugin cards must not crowd the person's own items out of the Glance):
``max_new_words`` new cards per run and ``max_cards`` cards on the pulse at once. While the pulse
is full the notes are not handed to the model and the cursor stays put, so those notes wait and
are read once the person takes cards off the pulse (or archives them).

The cursor move is proposed with ``commit``: the runtime writes it once the model run succeeded
(at once when there is nothing for the model), and refuses it if another run moved it first.

The Words screen (PLG.47) is filled here on every run, after the cards are checked: the words that
come back now, each with its sentence and its note, and how many words there are. With none due
it says what the page holds, how words get there and when the next one comes back. A refresh cron
(``REFRESH``) only fills the screen and never reaches the model; opening the screen runs nothing.
A row's Open (``open-card``, a ``handler_only`` action) opens the word's card.

Make a card (``make-card``, an action on words selected in a note, HLT.2) makes the card at once,
with no model: the selected words are the word and the sentence around them in the note is its
sentence. It claims the word as the model does, so a word with a card is not carded twice, and
says on the highlight what came of it, opening the card. The next run registers and schedules it.
"""

import re
import unicodedata
from datetime import UTC, datetime, timedelta

BATCH = 5  # notes per run, so one model run fits the harness timeout
SCAN = 40  # objects looked at per run (own cards are handled here and cost no model call)
KNOWN_MAX = 2000  # words listed for the model so it does not suggest them again
DAY = 86400
CLAIM_TTL = timedelta(hours=24)  # a claimed word with no card after this long is freed (#394)
DEFAULTS = {"first_interval_days": 1, "max_new_words": 5, "max_cards": 60}
LIMITS = {"first_interval_days": (1, 365), "max_new_words": (1, 20), "max_cards": (1, 200)}
ID = "vocabulary-review"
REFRESH = "0 9,12,15,21 * * *"  # the cron that only fills the screen (manifest's expression)
OPEN = "open-card"
MAKE = "make-card"
WORD_MAX = 40
SENTENCE_MAX = 600
MARKS = str.maketrans("", "", "*_~`")  # dropped before matching, as the core does
SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|\n\s*\n|\n(?=\s*[-*>#])")
TODAY_MAX = 50  # words on the screen (a List's most there)
SHOW_FIRST = 6  # of which shown before Show more
WEEKS = 8  # weeks in the new-words line
QUOTE_MAX = 140


def word_key(word):
    """How two spellings of one word are matched: Unicode NFC, trimmed, lowercase."""
    return unicodedata.normalize("NFC", word).strip().lower()


def word_record_id(plugin_id, word):
    """The id of a word's ``words`` record: the same word always lands on the same record."""
    return f"{plugin_id}:w:{word_key(word)}"


def setting(config, name):
    value = config.get(name)
    low, high = LIMITS[name]
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    return DEFAULTS[name]


def text_setting(config, name, default):
    value = config.get(name)
    return value.strip()[:40] if isinstance(value, str) and value.strip() else default


def all_records(ctx, collection):
    out, after = [], None
    while len(out) < KNOWN_MAX:
        page = ctx.query_page(collection, after=after, limit=200)
        out += page["records"]
        if not page["has_more"]:
            break
        after = page["next_after"]
    return out


def free_stale_claims(ctx):
    """Delete the ``words`` records that claim a word but never got a card (the run stopped between
    the claim and the card) and are older than ``CLAIM_TTL``, so the word can be claimed again."""
    cutoff = ctx.at - CLAIM_TTL
    stale = [
        r.id
        for r in all_records(ctx, "words")
        if "card_id" not in r.data and datetime.fromisoformat(r.updated_at).astimezone(UTC) < cutoff
    ]
    for record_id in stale:
        ctx.delete_record("words", record_id)


def on_pulse(ctx, card_id):
    try:
        return ctx.get_pulse(card_id) is not None
    except ctx.ToolError:  # archived or gone: it no longer counts
        return False


def check_card(ctx, card_id, cards, state):
    """Register a new word's card and schedule it, or take a stray card off the pulse."""
    named = ctx.query_records("words", target_object_id=card_id, limit=1)
    if not named:  # no word names this card: never on the pulse
        ctx.remove_pulse(card_id)
        return
    record = named[0]
    key = word_key(record.data["word"])
    first = cards.get(key)
    if first is not None and first != card_id:  # a second card for a known word
        ctx.remove_pulse(card_id)
        if record.data.get("card_id") != first:  # the word's record names the first card again
            data = {**record.data, "card_id": first}
            ctx.put_record("words", data, target_object_id=first, record_id=record.id)
        return
    if first == card_id:  # already registered by an earlier run: the person's choices stand
        return
    ctx.put_record(
        "cards",
        {"word": record.data["word"], "card_id": card_id},
        target_object_id=card_id,
        record_id=f"{ctx.plugin_id}:c:{key}"[:64],
    )
    cards[key] = card_id
    if state["active"] < state["max_cards"] and state["added"] < state["max_new"]:
        ctx.set_pulse(card_id, "elastic", state["interval"])
        state["active"] += 1
        state["added"] += 1
    else:
        ctx.remove_pulse(card_id)


def handle(ctx, trigger, payload):
    if trigger["type"] == "action" and trigger["id"] == OPEN:
        return open_card(ctx, payload)
    if trigger["type"] == "action" and trigger["id"] == MAKE:
        return make_card(ctx, payload)
    if trigger["type"] == "cron" and trigger.get("expr") == REFRESH:
        publish_screen(ctx)
        return None
    result = review(ctx)
    publish_screen(ctx)
    return result


def review(ctx):
    """Check the cards made since the cursor and pick the notes for the model (module doc)."""
    config = ctx.config
    registered = all_records(ctx, "cards")
    cards = {}  # word -> its card; newest first from query_page, so the oldest record wins
    for record in registered:
        cards[word_key(record.data["word"])] = record.data["card_id"]
    state = {
        "active": sum(on_pulse(ctx, card_id) for card_id in set(cards.values())),
        "added": 0,
        "max_cards": setting(config, "max_cards"),
        "max_new": setting(config, "max_new_words"),
        "interval": setting(config, "first_interval_days") * DAY,
    }
    saved = ctx.query_records("cursor", limit=1)
    after = (saved[0].data["updated_at"], saved[0].data["object_id"]) if saved else None
    rows = ctx.list_objects(after, limit=SCAN)
    if not rows:
        return None
    mine = f"plugin:{ctx.plugin_id}"
    full = state["active"] >= state["max_cards"]
    notes, last = [], None
    for row in rows:
        if row["created_by"] == mine:
            check_card(ctx, row["id"], cards, state)
        elif row["created_by"] == "human":
            if full:  # the pulse is full: this note waits, and so does everything after it
                break
            if len(notes) == BATCH:
                break
            notes.append({"id": row["id"], "title": row["title"]})
        last = row
    if last is None:  # the first row is a note that has to wait: nothing moves
        return None
    move = {
        "collection": "cursor",
        "record_id": saved[0].id if saved else f"{ctx.plugin_id}:cursor",  # one cursor, upserted
        "data": {"updated_at": last["updated_at"], "object_id": last["id"]},
        "expect": saved[0].data if saved else None,  # refused if another run moved it first
    }
    # the cards this run scheduled were made by the last run: the new ones count from here
    room = min(state["max_new"], state["max_cards"] - state["active"])
    if not notes:  # only cards in this stretch: the cursor moves, no model run
        return {"commit": [move]}
    if room <= 0:  # the pulse filled up during this run: the notes wait
        return None
    free_stale_claims(ctx)
    known = sorted({r.data["word"] for r in all_records(ctx, "words")})
    return {
        "commit": [move],
        "notes": notes,
        "known_words": known,
        "max_new_words": room,
        "language": text_setting(config, "language", "any"),
        "level": text_setting(config, "level", "intermediate"),
    }


# --- the Words screen (PLG.47) ---


def section_id(section):
    return f"plugin:{ID}:screen:words:{section}"


def publish_screen(ctx):
    """Fill the Words screen: today's words with the command, and the numbers."""
    for section, components in screen_sections(ctx).items():
        ctx.publish_surface("screen", components, surface_id=section_id(section))


def screen_sections(ctx):
    cards = {}  # card id -> its cards record, the oldest per word (as in ``handle``)
    for record in all_records(ctx, "cards"):
        cards[record.data["card_id"]] = record
    due = [d for d in ctx.list_due(limit=TODAY_MAX) if d["object_id"] in cards]
    rows = [_word_row(ctx, d) for d in due]
    if rows:
        listed = [{"id": "list", "component": "List", "title": "Today", "items": rows}]
        if len(rows) > SHOW_FIRST + 1:
            listed[0]["showFirst"] = SHOW_FIRST
    else:
        later = _next_due(ctx, cards)
        listed = [
            {"id": "about", "component": "Text",
             "text": "Words you may not know from your notes come back here, one card each. "
                     "Or select a word in a note and press Make a card."},
            {"id": "list", "component": "Text", "variant": "caption",
             "text": f"The next one comes back {_when(ctx, later)}." if later
                     else "No words come back now."},
        ]  # fmt: skip
    children = [c["id"] for c in listed]
    parts = list(listed)
    # with as many words coming back as the settings allow, a search adds none: no button
    if sum(on_pulse(ctx, card_id) for card_id in cards) < setting(ctx.config, "max_cards"):
        find = {"id": "find", "component": "Button", "variant": "primary", "child": "find_label",
                "action": {"event": {"name": f"{ID}.find-words"}}}  # fmt: skip
        children.append("acts")
        parts += [
            {"id": "acts", "component": "Row", "children": ["find"]},
            find,
            {"id": "find_label", "component": "Text", "text": "Find new words"},
        ]
    today = [{"id": "root", "component": "Column", "children": children}, *parts]
    return {"today": today, "numbers": _numbers(ctx, list(cards.values()))}


def _next_due(ctx, cards):
    """The first time after now one of ``cards`` comes back, or None."""
    dates = []
    for card_id in cards:
        try:
            found = ctx.get_pulse(card_id)
        except ctx.ToolError:  # archived or gone
            continue
        if found:
            due = datetime.fromisoformat(found["next_due_at"])
            if due > ctx.at:
                dates.append(due)
    return min(dates, default=None)


def _when(ctx, due):
    """``due`` in the owner's words and time zone: later today, on Thursday, on 3 February."""
    tz = ctx.policy.timezone
    day = due.astimezone(tz).date()
    days = (day - ctx.at.astimezone(tz).date()).days
    if days == 0:
        return "later today"
    if days == 1:
        return "tomorrow"
    return f"on {day:%A}" if days < 7 else f"on {day.day} {day:%B}"


def _word_row(ctx, due):
    """A word that comes back: the sentence it came from and its note, and Open for its card."""
    found = ctx.query_records("words", target_object_id=due["object_id"], limit=1)
    row = {"title": due["title"] or "A word"}
    if found:
        sentence = " ".join(found[0].data["sentence"].split())
        if len(sentence) > QUOTE_MAX:
            sentence = sentence[: QUOTE_MAX - 1].rstrip() + "…"
        source = ctx.get_object(found[0].data["source_id"])
        where = _label(source) if source and not source.get("archived_at") else None
        row["caption"] = f"“{sentence}”" + (f" · {where}" if where else "")
    event = {"name": f"{ID}.{OPEN}", "context": {"id": due["object_id"]}}
    return {**row, "action": {"label": "Open", "action": {"event": event}}}


def _label(note):
    title = note.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()[:80]
    blocks = note.get("blocks", {}).get("blocks") if isinstance(note.get("blocks"), dict) else None
    for block in blocks or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            for line in block["text"].splitlines():
                text = line.lstrip("#>-*0123456789. ").strip()
                if text:
                    return text[:80]
    return None


def _numbers(ctx, cards):
    """The words that came this month against last month, and new words per week (8 weeks). A
    figure says how it compares with itself or is left out (docs/UI_GUIDELINES.md §2.11): the total
    only grows, so it is not shown, and a line of zeros is not drawn."""
    tz = ctx.policy.timezone
    today = ctx.at.astimezone(tz).date()
    monday = today - timedelta(days=today.weekday())
    weeks = [monday - timedelta(weeks=n) for n in range(WEEKS - 1, -1, -1)]
    last = today.replace(day=1) - timedelta(days=1)
    per_week = [0] * WEEKS
    this_month = last_month = 0
    for record in cards:  # a cards record is written once, when its word's card is registered
        day = datetime.fromisoformat(record.updated_at).astimezone(tz).date()
        this_month += (day.year, day.month) == (today.year, today.month)
        last_month += (day.year, day.month) == (last.year, last.month)
        n = (day - weeks[0]).days // 7
        if 0 <= n < WEEKS:
            per_week[n] += 1
    if not (this_month or last_month or any(per_week)):
        return [{"id": "root", "component": "Column", "children": []}]
    month = {"id": "month", "component": "Stat", "label": "New this month",
             "value": str(this_month),
             "caption": f"Last month: {last_month}" if last_month else "None last month"}  # fmt: skip
    children = ["month"]
    parts = [month]
    if any(per_week):
        # no dates along it: the renderer's table for screen readers would widen a phone's page
        parts.append({"id": "line", "component": "Chart", "kind": "sparkline",
                      "title": "New words per week", "caption": f"Last {WEEKS} weeks",
                      "series": [{"label": "New words", "values": per_week}]})  # fmt: skip
        children.append("line")
    return [{"id": "root", "component": "Column", "children": children}, *parts]


def open_card(ctx, payload):
    """A row's Open: ``{"open": <id>}`` for a card that is still there."""
    object_id = payload.get("id") if isinstance(payload, dict) else None
    found = ctx.get_object(object_id) if isinstance(object_id, str) and object_id else None
    if found is None or found.get("archived_at"):
        return {"done": "That card is no longer here"}
    return {"open": found["id"]}


# --- Make a card, on words selected in a note (HLT.2) ---


def make_card(ctx, payload):
    """The selected words as a card: ``{"done": ...}``, the card's line put on the highlight."""
    highlight_id = payload.get("highlight_id") if isinstance(payload, dict) else None
    found = ctx.highlight(highlight_id) if isinstance(highlight_id, str) else None
    if found is None:
        return {"done": "Those words are no longer highlighted"}
    word = " ".join(found["quote"].split())
    if len(word) > WORD_MAX:
        return {"done": "Select a word or a few words to make a card"}
    note = ctx.get_object(found["object_id"])
    sentence = _sentence(_text(note), found) or word
    record_id = word_record_id(ctx.plugin_id, word)
    known = [r for r in all_records(ctx, "words") if r.id == record_id and r.data.get("card_id")]
    if known:
        card_id = known[0].data["card_id"]
        ctx.add_outcome(found["id"], f"Card made: {word}"[:120], object_id=card_id)
        return {"done": f"{word} has a card already"}
    blocks = {"version": 1, "blocks": [{"id": "b0", "type": "markdown", "text": f"> {sentence}"}]}
    card = ctx.create_object("vocab.card", title=word, blocks=blocks)
    data = {"word": word, "sentence": sentence, "source_id": found["object_id"],
            "card_id": card["id"]}  # fmt: skip
    ctx.put_record("words", data, target_object_id=card["id"], record_id=record_id)
    ctx.add_outcome(found["id"], f"Card made: {word}"[:120], object_id=card["id"])
    return {"done": f"Card made: {word}"}


def _text(note):
    blocks = note.get("blocks", {}).get("blocks") if isinstance(note, dict) else None
    texts = [
        b["text"] for b in blocks or []
        if isinstance(b, dict) and b.get("type") == "markdown" and isinstance(b.get("text"), str)
    ]  # fmt: skip
    return "\n\n".join(texts)


def _normal(text):
    """``text`` (already NFC) without the marks ``* _ ~ ` `` and each run of white space one space,
    with the index in ``text`` of every character kept."""
    out, at = [], []
    for i, ch in enumerate(text):
        if ch in "*_~`":
            continue
        if ch.isspace():
            if out and out[-1] == " ":
                continue
            ch = " "
        out.append(ch)
        at.append(i)
    return "".join(out), at


def _words(text):
    return " ".join(unicodedata.normalize("NFC", text).translate(MARKS).split())


def locate(text, quote, prefix="", suffix=""):
    """Where ``quote`` is in ``text`` now, as ``(start, end)`` in ``text`` after NFC; None: lost.
    The core's rule for a highlight's words: the quote with its prefix and suffix around it wins
    (the first such place); else the quote alone when it is there once."""
    full, at = _normal(unicodedata.normalize("NFC", text))
    q, p, s = _words(quote), _words(prefix), _words(suffix)
    if not q:
        return None
    places = [i for i in range(len(full)) if full.startswith(q, i)]
    for i in places:
        before, after = full[:i].rstrip(), full[i + len(q) :].lstrip()
        if before.endswith(p) and after.startswith(s):
            return at[i], at[i + len(q) - 1] + 1
    if len(places) == 1:
        return at[places[0]], at[places[0] + len(q) - 1] + 1
    return None


def _sentence(text, found):
    """The sentence of ``text`` the highlighted words are in, as written, or None when lost."""
    place = locate(text, found["quote"], found["prefix"], found["suffix"])
    if place is None:
        return None
    text = unicodedata.normalize("NFC", text)
    start, end = place
    starts = [0] + [m.end() for m in SENTENCE_END.finditer(text) if m.end() <= start]
    ends = [m.start() for m in SENTENCE_END.finditer(text) if m.start() >= end] + [len(text)]
    sentence = " ".join(text[starts[-1] : ends[0]].lstrip("#>-* ").split())
    return sentence[:SENTENCE_MAX] or None
