"""Vocabulario con repetición espaciada a partir de una nota de Gluos.

Las tarjetas se leen de la nota «Vocabulario» (configurable): cada tarjeta puede
escribirse en dos líneas «**Anverso:** …» y «**Reverso:** …», o en una línea
`anverso || reverso`; el comentario `<!--SR:fecha,intervalo,ease-->` de Obsidian
aporta su repetición espaciada. Cada tarjeta muestra el anverso, esconde el reverso
y programa el siguiente repaso según lo que el dueño recuerde.

Pantallas:
- `plugin:vocabulary-review:screen:words:today`: la tarjeta que toca repasar hoy.
- `plugin:vocabulary-review:screen:words:numbers`: cuántas quedan, cuántas hay y las próximas.
- `plugin:vocabulary-review:glance`: la misma tarjeta en Home mientras haya algo por repasar.
"""

import hashlib
import re
from datetime import date, timedelta

PLUGIN = "vocabulary-review"
HOME_SURFACE = f"plugin:{PLUGIN}:glance"
SCREEN_MAIN = f"plugin:{PLUGIN}:screen:words:today"
SCREEN_SIDE = f"plugin:{PLUGIN}:screen:words:numbers"
SESSION_ID = f"{PLUGIN}:session"
META_ID = f"{PLUGIN}:meta"
DEFAULT_NOTE_TITLE = "Vocabulario"
MAX_EASE = 5.0
GRADES = ("again", "hard", "good", "easy")
GRADE_WORDS = {"again": "Otra vez", "hard": "Difícil", "good": "Bien", "easy": "Fácil"}
CARD_FIELDS = (
    "front",
    "back",
    "category",
    "due",
    "interval",
    "ease",
    "reps",
    "lapses",
    "last_review",
    "last_grade",
    "sr",
)
CARD_RE = re.compile(r"^\s*(.+?)\s*\|\|\s*(.+?)\s*$")
LABEL_RE = re.compile(
    r"^\s*(?:\*\*)?\s*(anverso|reverso|front|back)\s*(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.*?)\s*$",
    re.IGNORECASE,
)
SR_RE = re.compile(
    r"<!--\s*SR:\s*!?\s*([^,>\s]+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*-->", re.IGNORECASE
)


def _clean(value):
    return str(value or "").strip()


def _trim(value, limit):
    text = _clean(value)
    return text if len(text) <= limit else text[:limit].rstrip()


def _join(parts, sep=" · "):
    return sep.join(part for part in parts if part)


def _strip_md(text):
    text = re.sub(r"[*_`]+", "", _clean(text))
    return re.sub(r"\s+", " ", text).strip()


def _today(ctx):
    return ctx.at.astimezone(ctx.policy.timezone).date()


def _date_es(value):
    text = _clean(value)
    try:
        return date.fromisoformat(text[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return text


def _card_key(back):
    plain = re.split(r"\.\s", _clean(back), maxsplit=1)[0]
    plain = _strip_md(plain or back)
    return re.sub(r"\s+", " ", plain).strip(" .,;:¡!¿?\"'«»()[]{}-—–").casefold()


def _card_id(key):
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return f"{PLUGIN}:card:{digest}"


def _load_cards(ctx):
    cards = []
    after = None
    while True:
        page = ctx.query_page("cards", after=after, limit=200)
        for record in page.get("records", []):
            cards.append({"id": record.id, "data": record.data})
        if not page.get("has_more"):
            break
        after = page.get("next_after")
    return cards


def _read_one(ctx, collection, record_id):
    for record in ctx.query_records(collection, limit=200):
        if record.id == record_id:
            return record.data
    return None


def _read_session(ctx):
    data = _read_one(ctx, "session", SESSION_ID) or {}
    return {"card_id": _clean(data.get("card_id")), "revealed": bool(data.get("revealed"))}


def _read_meta(ctx):
    return _read_one(ctx, "meta", META_ID) or {}


def _note_title(ctx):
    config = getattr(ctx, "config", None)
    if isinstance(config, dict):
        title = _trim(config.get("note"), 120)
        if title:
            return title
    return DEFAULT_NOTE_TITLE


def _heading(line):
    line = _clean(line)
    if line.startswith("#"):
        return _trim(_strip_md(line.lstrip("#")), 200)
    if line.startswith("**") and line.endswith("**") and "||" not in line:
        return _trim(_strip_md(line), 200)
    return ""


def _parse_cards(text):
    cards = []
    category = ""
    pending = None
    pending_front = ""
    pending_sr = None
    pending_category = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        sr_match = SR_RE.search(line)
        if "||" in line:
            cleaned = SR_RE.sub("", line).strip()
            match = CARD_RE.match(cleaned)
            if match:
                front = _trim(match.group(1), 600)
                back = _trim(match.group(2), 600)
                if front and back:
                    pending = {
                        "front": front,
                        "back": back,
                        "category": _trim(category, 200),
                        "sr_match": sr_match,
                    }
                    cards.append(pending)
            pending_front = ""
            pending_sr = None
            continue
        label_match = LABEL_RE.match(line)
        if label_match:
            label = label_match.group(1).casefold()
            value = _trim(SR_RE.sub("", label_match.group(2)), 600)
            if label in ("anverso", "front"):
                pending = None
                pending_front = value
                pending_sr = sr_match
                pending_category = category
            else:
                front = pending_front
                back = value
                if front and back:
                    pending = {
                        "front": _trim(front, 600),
                        "back": back,
                        "category": _trim(pending_category or category, 200),
                        "sr_match": sr_match or pending_sr,
                    }
                    cards.append(pending)
                pending_front = ""
                pending_sr = None
            continue
        if sr_match:
            if pending is not None and pending.get("sr_match") is None:
                pending["sr_match"] = sr_match
            elif pending_front and pending_sr is None:
                pending_sr = sr_match
            elif cards and cards[-1].get("sr_match") is None and not pending_front:
                cards[-1]["sr_match"] = sr_match
            continue
        heading = _heading(line)
        if heading:
            category = heading
            pending = None
            pending_front = ""
            pending_sr = None
    return cards


def _parse_schedule(sr_match):
    if not sr_match:
        return None
    due_text = _clean(sr_match.group(1))[:10]
    try:
        due = date.fromisoformat(due_text)
    except ValueError:
        return None
    try:
        interval = int(sr_match.group(2))
    except ValueError:
        interval = 0
    try:
        ease_raw = int(sr_match.group(3))
    except ValueError:
        ease_raw = 250
    interval = max(0, min(3650, interval))
    ease = max(1.3, min(MAX_EASE, round(ease_raw / 100.0, 2)))
    reps = 0 if interval <= 1 else (1 if interval <= 6 else 2)
    signature = f"{due.isoformat()},{interval},{ease_raw}"
    return {
        "due": due.isoformat(),
        "interval": interval,
        "ease": ease,
        "reps": reps,
        "sr": signature,
    }


def _note_text(note):
    doc = note.get("blocks")
    if isinstance(doc, dict):
        blocks = doc.get("blocks")
    elif isinstance(doc, list):
        blocks = doc
    else:
        blocks = []
    parts = []
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "markdown":
                text = _clean(block.get("text"))
                if text:
                    parts.append(text)
    return "\n\n".join(parts)


def _find_note(ctx, title):
    wanted = _clean(title).casefold()
    objects = ctx.list_objects(limit=200) or []
    matches = [
        item
        for item in objects
        if isinstance(item, dict)
        and item.get("kind") == "note"
        and not item.get("archived_at")
        and _clean(item.get("title")).casefold() == wanted
    ]
    if not matches:
        return None, f"No encuentro la nota «{title}»"
    note = ctx.get_object(matches[0].get("id"))
    if not note or note.get("archived_at"):
        return None, f"No encuentro la nota «{title}»"
    return note, ""


def _migrate_existing(data):
    card = {key: data[key] for key in CARD_FIELDS if key in data}
    if not card.get("due"):
        card["due"] = date.today().isoformat()
    if "interval" not in card:
        card["interval"] = 0
    if "ease" not in card:
        card["ease"] = 2.5
    if "reps" not in card:
        card["reps"] = 0
    if "lapses" not in card:
        card["lapses"] = 0
    return card


def _sync(ctx, today):
    """Read the vocabulary note and merge its flashcards as cards."""
    title = _note_title(ctx)
    cards = {card["id"]: card["data"] for card in _load_cards(ctx)}
    note, error = _find_note(ctx, title)
    added = 0
    updated = 0
    removed = 0
    if not error:
        text = _note_text(note)
        parsed = _parse_cards(text)
        kept = {}
        for item in parsed:
            key = _card_key(item["back"])
            if not key:
                continue
            record_id = _card_id(key)
            if record_id in kept:
                continue
            schedule = _parse_schedule(item.get("sr_match"))
            sr_sig = schedule["sr"] if schedule else ""
            existing = cards.get(record_id)
            if existing is not None:
                data = _migrate_existing(existing)
                changed = False
                for field in ("front", "back", "category"):
                    value = item.get(field) or ""
                    if field == "category" and not value:
                        if field in data:
                            data.pop(field, None)
                            changed = True
                        continue
                    if data.get(field) != value:
                        data[field] = value
                        changed = True
                old_sr = _clean(data.get("sr"))
                if schedule and sr_sig != old_sr:
                    data["due"] = schedule["due"]
                    data["interval"] = schedule["interval"]
                    data["ease"] = schedule["ease"]
                    data["reps"] = schedule["reps"]
                    changed = True
                if _clean(data.get("sr")) != sr_sig:
                    data["sr"] = sr_sig
                    changed = True
                if changed:
                    ctx.put_record("cards", data, record_id=record_id)
                    updated += 1
                kept[record_id] = data
            else:
                data = {
                    "front": item["front"],
                    "back": item["back"],
                    "due": schedule["due"] if schedule else today.isoformat(),
                    "interval": schedule["interval"] if schedule else 0,
                    "ease": schedule["ease"] if schedule else 2.5,
                    "reps": schedule["reps"] if schedule else 0,
                    "lapses": 0,
                    "sr": sr_sig,
                }
                if item.get("category"):
                    data["category"] = item["category"]
                ctx.put_record("cards", data, record_id=record_id)
                added += 1
                kept[record_id] = data
        for record_id in list(cards):
            if record_id not in kept:
                ctx.delete_record("cards", record_id)
                removed += 1
        cards = kept

    meta = {"last_sync": ctx.at.isoformat(), "count": len(cards)}
    if error:
        meta["error"] = _trim(error, 200)
    ctx.put_record("meta", meta, record_id=META_ID)
    return (
        [{"id": record_id, "data": data} for record_id, data in cards.items()],
        meta,
        added,
        updated,
        removed,
        error,
    )


def _schedule(card, grade, today):
    ease = min(MAX_EASE, max(1.3, float(card.get("ease") or 2.5)))
    interval = int(card.get("interval") or 0)
    reps = int(card.get("reps") or 0)
    lapses = int(card.get("lapses") or 0)
    if grade == "again":
        interval = 1
        ease = max(1.3, ease - 0.2)
        reps = 0
        lapses += 1
    elif grade == "hard":
        interval = max(1, int(round(interval * 1.2))) if reps else 1
        ease = max(1.3, ease - 0.15)
        reps += 1
    elif grade == "good":
        if reps == 0:
            interval = 1
        elif reps == 1:
            interval = 6
        else:
            interval = max(1, int(round(interval * ease)))
        reps += 1
    elif grade == "easy":
        if reps == 0:
            interval = 4
        else:
            interval = max(1, int(round(interval * ease * 1.3)))
        ease = min(MAX_EASE, ease + 0.15)
        reps += 1
    interval = min(3650, max(1, interval))
    card["interval"] = interval
    card["ease"] = round(ease, 2)
    card["reps"] = reps
    card["lapses"] = lapses
    card["due"] = (today + timedelta(days=interval)).isoformat()
    card["last_review"] = today.isoformat()
    card["last_grade"] = grade
    return card


def _card_front(card):
    return _trim(card.get("front") or card.get("word") or "", 600)


def _card_back(card):
    return _trim(card.get("back") or card.get("note") or "", 600)


def _text(cid, text, variant=None, tone=None):
    comp = {"id": cid, "component": "Text", "text": text}
    if variant:
        comp["variant"] = variant
    if tone:
        comp["tone"] = tone
    return comp


def _button(cid, label, action, context=None, variant=None):
    button = {
        "id": cid,
        "component": "Button",
        "child": f"{cid}_label",
        "action": {"event": {"name": f"{PLUGIN}.{action}", "context": context or {}}},
    }
    if variant:
        button["variant"] = variant
    return [button, _text(f"{cid}_label", label)]


def _source_line(card):
    category = _trim(card.get("category"), 120)
    if category:
        return category
    chapter = _clean(card.get("chapter"))
    if chapter.isdigit():
        chapter = f"cap. {chapter}"
    return _join([_trim(card.get("book"), 90), _trim(chapter, 80)]) or "Nota de vocabulario"


def _progress_text(due_count):
    return "1 por repasar hoy" if due_count == 1 else f"{due_count} por repasar hoy"


def _answer_markdown(card):
    answer = _card_back(card)
    if not answer or answer.startswith(("**", "*", "_", "`")):
        return answer
    match = re.match(r"^([^*_`\n]{1,60})\.\s+(.+)$", answer)
    if match:
        term = match.group(1).strip()
        rest = match.group(2).strip()
        if term and rest:
            return f"**{term}**. {rest}"
    return answer


def _answer_components(prefix, card):
    ids = [f"{prefix}_divider", f"{prefix}_back_label", f"{prefix}_answer"]
    comps = [
        {"id": ids[0], "component": "Divider"},
        _text(ids[1], "Reverso", "caption", "muted"),
    ]
    answer = _card_back(card)
    if answer:
        comps.append(_text(ids[2], _answer_markdown(card), "body"))
    else:
        comps.append(_text(ids[2], "Sin respuesta en la nota.", "caption", "muted"))
    return ids, comps


def _grade_row(prefix, card_id):
    children = []
    comps = []
    for grade in GRADES:
        cid = f"{prefix}_{grade}"
        variant = "primary" if grade == "good" else None
        button, label = _button(cid, GRADE_WORDS[grade], "grade", {"card_id": card_id, "grade": grade}, variant)
        comps.extend([button, label])
        children.append(cid)
    comps.insert(0, {"id": f"{prefix}_grades", "component": "Row", "children": children, "gap": "small"})
    return f"{prefix}_grades", comps


def _review_components(prefix, card_id, card, due_count, revealed, allow_skip):
    comps = []
    front = _card_front(card)
    if not revealed:
        children = ["title", "progress", "front", "source"]
        comps.extend(
            [
                _text("title", "Vocabulario", "title"),
                _text("progress", _progress_text(due_count), "caption", "muted"),
                _text("front", front, "heading"),
                _text("source", _source_line(card), "caption", "muted"),
            ]
        )
        show_id = f"{prefix}_show"
        show, show_label = _button(show_id, "Mostrar respuesta", "reveal", {"card_id": card_id}, "primary")
        comps.extend([show, show_label])
        children.append(show_id)
        if allow_skip and due_count > 1:
            skip_id = f"{prefix}_skip"
            skip, skip_label = _button(skip_id, "Saltar", "skip", {"card_id": card_id}, "borderless")
            comps.extend([skip, skip_label])
            children.append(skip_id)
        comps.insert(0, {"id": "root", "component": "Column", "children": children, "gap": "small"})
        return comps

    grade_id, grade_comps = _grade_row(prefix, card_id)
    answer_ids, answer_comps = _answer_components(prefix, card)
    comps.extend(
        [
            _text("title", "Vocabulario", "title"),
            _text("front", front, "heading"),
            _text("source", _source_line(card), "caption", "muted"),
            *answer_comps,
            *grade_comps,
        ]
    )
    comps.insert(
        0,
        {
            "id": "root",
            "component": "Column",
            "children": ["title", "front", "source", *answer_ids, grade_id],
            "gap": "small",
        },
    )
    return comps


def _publish_main(ctx, cards, due, session, today):
    if not due:
        if not cards:
            title = _note_title(ctx)
            comps = [
                {"id": "root", "component": "Column", "children": ["title", "empty", "hint", "sync"], "gap": "small"},
                _text("title", "Vocabulario", "title"),
                _text("empty", f"Aún no hay tarjetas en la nota «{title}»", "body"),
                _text("hint", "Añade tarjetas con **Anverso:** y **Reverso:** (o «anverso || reverso») a la nota.", "caption", "muted"),
            ]
            sync, sync_label = _button("sync", "Actualizar desde la nota", "sync")
            comps.extend([sync, sync_label])
            ctx.publish_surface("screen", comps, surface_id=SCREEN_MAIN)
            return
        upcoming = sorted(
            (card for card in cards if _clean(card["data"].get("due")) > today.isoformat()),
            key=lambda card: (_clean(card["data"].get("due")), _card_front(card["data"]).casefold()),
        )
        next_text = f"Próximo repaso: {_date_es(upcoming[0]['data'].get('due'))}" if upcoming else "No hay repasos pendientes."
        comps = [
            {"id": "root", "component": "Column", "children": ["title", "done", "next", "sync"], "gap": "small"},
            _text("title", "Vocabulario", "title"),
            _text("done", "Todo repasado por hoy", "body"),
            _text("next", next_text, "caption", "muted"),
        ]
        sync, sync_label = _button("sync", "Actualizar desde la nota", "sync")
        comps.extend([sync, sync_label])
        ctx.publish_surface("screen", comps, surface_id=SCREEN_MAIN)
        return

    card = next((item for item in due if item["id"] == session["card_id"]), due[0])
    comps = _review_components("review", card["id"], card["data"], len(due), session["revealed"], True)
    ctx.publish_surface("screen", comps, surface_id=SCREEN_MAIN)


def _publish_side(ctx, cards, due, meta, today):
    total = len(cards)
    upcoming = sorted(
        (card for card in cards if _clean(card["data"].get("due")) > today.isoformat()),
        key=lambda card: (_clean(card["data"].get("due")), _card_front(card["data"]).casefold()),
    )
    children = ["stats", "next", "sync"]
    comps = [
        {
            "id": "stats",
            "component": "Row",
            "children": ["due_stat", "total_stat"],
            "gap": "medium",
        },
        {"id": "due_stat", "component": "Stat", "label": "Por repasar", "value": str(len(due)), "icon": "clock"},
        {"id": "total_stat", "component": "Stat", "label": "Tarjetas", "value": str(total), "icon": "book"},
    ]
    next_text = f"Próximo repaso: {_date_es(upcoming[0]['data'].get('due'))}" if upcoming else ("Sin tarjetas todavía" if not total else "Sin repasos pendientes")
    comps.append(_text("next", next_text, "caption", "muted"))
    sync, sync_label = _button("sync", "Actualizar desde la nota", "sync")
    comps.extend([sync, sync_label])
    if meta.get("error"):
        comps.append(_text("sync_error", "No pude leer la nota de vocabulario.", "caption", "failed"))
        children.append("sync_error")
    if upcoming:
        items = []
        for card in upcoming[:8]:
            data = card["data"]
            caption = _join([_date_es(data.get("due")), _trim(data.get("category"), 50)])
            items.append({"title": _trim(_card_back(data) or _card_front(data), 80), "caption": caption or "Próximo repaso"})
        comps.append({"id": "upcoming", "component": "List", "title": "Próximas", "items": items})
        children.append("upcoming")
    comps.append({"id": "root", "component": "Column", "children": children, "gap": "small"})
    ctx.publish_surface("screen", comps, surface_id=SCREEN_SIDE)


def _publish_home(ctx, cards, due, session, today):
    total = len(cards)
    due_count = len(due)
    if due_count == 0:
        if total > 0:
            ctx.remove_surface(HOME_SURFACE)
            return
        title = _note_title(ctx)
        comps = [
            {"id": "root", "component": "Column", "children": ["title", "empty", "sync"], "gap": "small"},
            _text("title", "Vocabulario", "title"),
            _text("empty", f"Aún no hay tarjetas en la nota «{title}»", "caption", "muted"),
        ]
        sync, sync_label = _button("sync", "Actualizar desde la nota", "sync")
        comps.extend([sync, sync_label])
        ctx.publish_surface("glance", comps, surface_id=HOME_SURFACE)
        return

    card = next((item for item in due if item["id"] == session["card_id"]), due[0])
    comps = _review_components("home", card["id"], card["data"], due_count, session["revealed"], False)
    ctx.publish_surface("glance", comps, surface_id=HOME_SURFACE)


def _publish_all(ctx, cards, today, meta):
    session = _settle_session(ctx, cards, today)
    due = _due_cards(cards, today)
    _publish_main(ctx, cards, due, session, today)
    _publish_side(ctx, cards, due, meta, today)
    _publish_home(ctx, cards, due, session, today)
    return session, due


def _due_cards(cards, today):
    stamp = today.isoformat()
    due = [card for card in cards if _clean(card["data"].get("due")) <= stamp]
    due.sort(key=lambda card: (_clean(card["data"].get("due")), _card_front(card["data"]).casefold()))
    return due


def _settle_session(ctx, cards, today):
    session = _read_session(ctx)
    due = _due_cards(cards, today)
    due_ids = {card["id"] for card in due}
    card_id = session["card_id"] if session["card_id"] in due_ids else (due[0]["id"] if due else "")
    revealed = session["revealed"] if card_id and card_id == session["card_id"] else False
    if card_id != session["card_id"] or revealed != session["revealed"]:
        ctx.put_record("session", {"card_id": card_id, "revealed": revealed}, record_id=SESSION_ID)
    return {"card_id": card_id, "revealed": revealed}


def _tool_due(ctx):
    today = _today(ctx)
    cards = _load_cards(ctx)
    due = _due_cards(cards, today)
    upcoming = sorted(
        (card for card in cards if _clean(card["data"].get("due")) > today.isoformat()),
        key=lambda card: (_clean(card["data"].get("due")), _card_front(card["data"]).casefold()),
    )
    rows = [
        {
            "front": _card_front(card["data"]),
            "back": _card_back(card["data"]),
            "due": card["data"].get("due"),
            "category": card["data"].get("category"),
            "reps": card["data"].get("reps", 0),
            "interval": card["data"].get("interval", 0),
        }
        for card in due
    ]
    if due:
        done = f"Tienes {len(due)} tarjeta{'s' if len(due) != 1 else ''} por repasar hoy"
    else:
        done = "No tienes tarjetas por repasar hoy"
    answer = {
        "done": done,
        "due_count": len(due),
        "total": len(cards),
        "cards": rows,
    }
    if upcoming:
        answer["next_due"] = upcoming[0]["data"].get("due")
    return answer


def _action_reveal(ctx, payload, today):
    card_id = _clean((payload or {}).get("card_id"))
    cards = _load_cards(ctx)
    due = _due_cards(cards, today)
    due_ids = {card["id"] for card in due}
    if not card_id or card_id not in due_ids:
        session = _settle_session(ctx, cards, today)
    else:
        session = {"card_id": card_id, "revealed": True}
        ctx.put_record("session", session, record_id=SESSION_ID)
    meta = _read_meta(ctx)
    _publish_all(ctx, cards, today, meta)
    return {"done": "Respuesta a la vista" if session["revealed"] else "No hay tarjeta que mostrar"}


def _action_grade(ctx, payload, today):
    payload = payload or {}
    card_id = _clean(payload.get("card_id"))
    grade = _clean(payload.get("grade"))
    if grade not in GRADES:
        return {"done": "No entendí la valoración", "ok": False}
    cards = {card["id"]: card["data"] for card in _load_cards(ctx)}
    if card_id not in cards:
        return {"done": "Esa tarjeta ya no existe", "ok": False}
    card = _migrate_existing(cards[card_id])
    _schedule(card, grade, today)
    ctx.put_record("cards", card, record_id=card_id)
    cards[card_id] = card
    all_cards = [{"id": rid, "data": data} for rid, data in cards.items()]
    due = _due_cards(all_cards, today)
    next_id = due[0]["id"] if due else ""
    session = {"card_id": next_id, "revealed": False}
    ctx.put_record("session", session, record_id=SESSION_ID)
    meta = _read_meta(ctx)
    _publish_all(ctx, all_cards, today, meta)
    days = card["interval"]
    when = "mañana" if days == 1 else f"en {days} días"
    return {"done": f"«{_card_back(card)}»: {GRADE_WORDS[grade]}, vuelve {when}"}


def _action_skip(ctx, payload, today):
    payload = payload or {}
    card_id = _clean(payload.get("card_id"))
    cards = _load_cards(ctx)
    due = _due_cards(cards, today)
    if len(due) <= 1:
        return {"done": "Solo queda una tarjeta por repasar"}
    ids = [card["id"] for card in due]
    current = card_id if card_id in ids else ids[0]
    next_id = ids[(ids.index(current) + 1) % len(ids)]
    session = {"card_id": next_id, "revealed": False}
    ctx.put_record("session", session, record_id=SESSION_ID)
    meta = _read_meta(ctx)
    _publish_all(ctx, cards, today, meta)
    return {"done": "Siguiente tarjeta"}


def _action_sync(ctx, today):
    cards, meta, added, updated, removed, error = _sync(ctx, today)
    _publish_all(ctx, cards, today, meta)
    if error:
        return {"done": error + "; tus tarjetas siguen disponibles", "synced": False}
    bits = [f"{len(cards)} tarjeta{'s' if len(cards) != 1 else ''}"]
    if added:
        bits.append(f"{added} nueva{'s' if added != 1 else ''}")
    return {"done": "Actualizado: " + ", ".join(bits), "synced": True, "added": added, "updated": updated, "removed": removed}


def handle(ctx, trigger, payload):
    trigger = trigger or {}
    kind = trigger.get("type")
    today = _today(ctx)
    if kind == "tool":
        if trigger.get("name") == "due":
            return _tool_due(ctx)
        return {"done": "Herramienta desconocida"}
    if kind == "action":
        action = trigger.get("id")
        if action == "sync":
            return _action_sync(ctx, today)
        if action == "reveal":
            return _action_reveal(ctx, payload, today)
        if action == "grade":
            return _action_grade(ctx, payload, today)
        if action == "skip":
            return _action_skip(ctx, payload, today)
        return {"done": "Acción desconocida"}
    # cron and on_enabled: refresh cards from the vocabulary note and redraw everything.
    cards, meta, added, updated, removed, error = _sync(ctx, today)
    session, due = _publish_all(ctx, cards, today, meta)
    if error:
        return {"cards": len(cards), "due": len(due), "synced": False, "error": error}
    return {"cards": len(cards), "due": len(due), "added": added, "updated": updated, "removed": removed, "synced": True}
