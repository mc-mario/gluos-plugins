"""Vocabulario con repetición espaciada a partir de las palabras de BookOrbit.

Las palabras salen de los subrayados cortos que el dueño anota en BookOrbit, leídos con la
herramienta `words` del plugin BookOrbit + Hardcover. Cada palabra es una tarjeta con su
siguiente repaso (SM-2 sencillo): se muestra la palabra, se esconde la respuesta y se
programa el próximo repaso según lo que el dueño recuerde.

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
GRADES = ("again", "hard", "good", "easy")
GRADE_WORDS = {"again": "Otra vez", "hard": "Difícil", "good": "Bien", "easy": "Fácil"}


def _clean(value):
    return str(value or "").strip()


def _trim(value, limit):
    text = _clean(value)
    return text if len(text) <= limit else text[:limit].rstrip()


def _join(parts, sep=" · "):
    return sep.join(part for part in parts if part)


def _today(ctx):
    return ctx.at.astimezone(ctx.policy.timezone).date()


def _date_es(value):
    text = _clean(value)
    try:
        return date.fromisoformat(text[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return text


def _word_key(word):
    return re.sub(r"\s+", " ", word.strip()).casefold()


def _clean_word(value):
    text = re.sub(r"\s+", " ", _clean(value))
    text = text.strip(" \t\r\n.,;:¡!¿?\"'«»()[]{}-—–")
    return _trim(text, 120)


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


def _due_cards(cards, today):
    stamp = today.isoformat()
    due = [card for card in cards if _clean(card["data"].get("due")) <= stamp]
    due.sort(key=lambda card: (_clean(card["data"].get("due")), _clean(card["data"].get("word")).casefold()))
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


def _sync(ctx, today):
    """Pull the owner's short BookOrbit highlights and merge them as cards."""
    rows = []
    error = ""
    try:
        answer = ctx.call_tool("bookorbit-hardcover", "words", {"limit": 100})
        rows = answer.get("words") if isinstance(answer, dict) else []
        if not isinstance(rows, list):
            rows = []
    except Exception:
        error = "No pude leer las palabras de BookOrbit"
        rows = []

    cards = {card["id"]: card["data"] for card in _load_cards(ctx)}
    added = 0
    updated = 0
    if not error:
        for row in rows:
            if not isinstance(row, dict):
                continue
            word = _clean_word(row.get("word"))
            if not word:
                continue
            key = _word_key(word)
            if not key:
                continue
            record_id = _card_id(key)
            new_at = _trim(row.get("at"), 40)
            metadata = {
                "note": _trim(row.get("note"), 600),
                "book": _trim(row.get("book"), 200),
                "author": _trim(row.get("author"), 200),
                "chapter": _trim(row.get("chapter"), 200),
                "at": new_at,
            }
            book_id = row.get("book_id")
            if isinstance(book_id, bool):
                book_id = None
            if isinstance(book_id, int) and book_id > 0:
                metadata["book_id"] = book_id
            else:
                book_id = None

            if record_id in cards:
                data = dict(cards[record_id])
                old_at = _clean(data.get("at"))
                newer = bool(new_at) and (not old_at or new_at >= old_at)
                changed = False
                if newer or not old_at:
                    for field in ("note", "book", "author", "chapter", "at"):
                        value = metadata.get(field)
                        if value and data.get(field) != value:
                            data[field] = value
                            changed = True
                    if book_id is not None and data.get("book_id") != book_id:
                        data["book_id"] = book_id
                        changed = True
                elif not data.get("note") and metadata.get("note"):
                    data["note"] = metadata["note"]
                    changed = True
                if changed:
                    ctx.put_record("cards", data, record_id=record_id)
                    cards[record_id] = data
                    updated += 1
            else:
                data = {
                    "word": word,
                    "due": today.isoformat(),
                    "interval": 0,
                    "ease": 2.5,
                    "reps": 0,
                    "lapses": 0,
                }
                for field, value in metadata.items():
                    if value:
                        data[field] = value
                ctx.put_record("cards", data, record_id=record_id)
                cards[record_id] = data
                added += 1

    meta = {"last_sync": ctx.at.isoformat(), "count": len(cards)}
    if error:
        meta["error"] = error
    ctx.put_record("meta", meta, record_id=META_ID)
    return [{"id": record_id, "data": data} for record_id, data in cards.items()], meta, added, updated, error


def _schedule(card, grade, today):
    ease = float(card.get("ease") or 2.5)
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
        ease = min(3.0, ease + 0.15)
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
    chapter = _clean(card.get("chapter"))
    if chapter.isdigit():
        chapter = f"cap. {chapter}"
    return _join([_trim(card.get("book"), 90), _trim(chapter, 80)]) or "BookOrbit"


def _progress_text(due_count):
    return "1 por repasar hoy" if due_count == 1 else f"{due_count} por repasar hoy"


def _answer_components(prefix, card):
    note = _clean(card.get("note"))
    if note:
        return [_text(f"{prefix}_answer", note, "body")]
    return [_text(f"{prefix}_answer", "Sin nota en BookOrbit; recuerda qué significa en el libro.", "caption", "muted")]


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
    if not revealed:
        children = ["title", "progress", "word", "source"]
        comps.extend(
            [
                _text("title", "Vocabulario", "title"),
                _text("progress", _progress_text(due_count), "caption", "muted"),
                _text("word", _trim(card.get("word"), 120), "heading"),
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

    answer_id = f"{prefix}_answer"
    grade_id, grade_comps = _grade_row(prefix, card_id)
    comps.extend(
        [
            _text("title", "Vocabulario", "title"),
            _text("word", _trim(card.get("word"), 120), "heading"),
            _text("source", _source_line(card), "caption", "muted"),
            *_answer_components(prefix, card),
            *grade_comps,
        ]
    )
    comps.insert(
        0,
        {
            "id": "root",
            "component": "Column",
            "children": ["title", "word", "source", answer_id, grade_id],
            "gap": "small",
        },
    )
    return comps


def _publish_main(ctx, cards, due, session, today):
    if not due:
        if not cards:
            comps = [
                {"id": "root", "component": "Column", "children": ["title", "empty", "hint", "sync"], "gap": "small"},
                _text("title", "Vocabulario", "title"),
                _text("empty", "Aún no hay palabras de BookOrbit", "body"),
                _text("hint", "Salen de tus subrayados cortos en BookOrbit.", "caption", "muted"),
            ]
            sync, sync_label = _button("sync", "Actualizar palabras", "sync")
            comps.extend([sync, sync_label])
            ctx.publish_surface("screen", comps, surface_id=SCREEN_MAIN)
            return
        upcoming = sorted(
            (card for card in cards if _clean(card["data"].get("due")) > today.isoformat()),
            key=lambda card: (_clean(card["data"].get("due")), _clean(card["data"].get("word")).casefold()),
        )
        next_text = f"Próximo repaso: {_date_es(upcoming[0]['data'].get('due'))}" if upcoming else "No hay repasos pendientes."
        comps = [
            {"id": "root", "component": "Column", "children": ["title", "done", "next", "sync"], "gap": "small"},
            _text("title", "Vocabulario", "title"),
            _text("done", "Todo repasado por hoy", "body"),
            _text("next", next_text, "caption", "muted"),
        ]
        sync, sync_label = _button("sync", "Actualizar palabras", "sync")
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
        key=lambda card: (_clean(card["data"].get("due")), _clean(card["data"].get("word")).casefold()),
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
    sync, sync_label = _button("sync", "Actualizar desde BookOrbit", "sync")
    comps.extend([sync, sync_label])
    if meta.get("error"):
        comps.append(_text("sync_error", "No pude actualizar desde BookOrbit.", "caption", "failed"))
        children.append("sync_error")
    if upcoming:
        items = []
        for card in upcoming[:8]:
            data = card["data"]
            caption = _join([_date_es(data.get("due")), _trim(data.get("book"), 50)])
            items.append({"title": _trim(data.get("word"), 80), "caption": caption or "Próximo repaso"})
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
        comps = [
            {"id": "root", "component": "Column", "children": ["title", "empty", "sync"], "gap": "small"},
            _text("title", "Vocabulario", "title"),
            _text("empty", "Aún no hay palabras de BookOrbit", "caption", "muted"),
        ]
        sync, sync_label = _button("sync", "Actualizar palabras", "sync")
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


def _tool_due(ctx):
    today = _today(ctx)
    cards = _load_cards(ctx)
    due = _due_cards(cards, today)
    upcoming = sorted(
        (card for card in cards if _clean(card["data"].get("due")) > today.isoformat()),
        key=lambda card: (_clean(card["data"].get("due")), _clean(card["data"].get("word")).casefold()),
    )
    rows = [
        {
            "word": card["data"].get("word"),
            "due": card["data"].get("due"),
            "book": card["data"].get("book"),
            "note": card["data"].get("note"),
            "reps": card["data"].get("reps", 0),
            "interval": card["data"].get("interval", 0),
        }
        for card in due
    ]
    if due:
        done = f"Tienes {len(due)} palabra{'s' if len(due) != 1 else ''} por repasar hoy"
    else:
        done = "No tienes palabras por repasar hoy"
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
    card = dict(cards[card_id])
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
    return {"done": f"«{card['word']}»: {GRADE_WORDS[grade]}, vuelve {when}"}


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
    return {"done": "Siguiente palabra"}


def _action_sync(ctx, today):
    cards, meta, added, updated, error = _sync(ctx, today)
    _publish_all(ctx, cards, today, meta)
    if error:
        return {"done": error + "; tus tarjetas siguen disponibles", "synced": False}
    bits = [f"{len(cards)} tarjeta{'s' if len(cards) != 1 else ''}"]
    if added:
        bits.append(f"{added} nueva{'s' if added != 1 else ''}")
    return {"done": "Actualizado: " + ", ".join(bits), "synced": True, "added": added, "updated": updated}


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
    # cron and on_enabled: refresh words from BookOrbit and redraw everything.
    cards, meta, added, updated, error = _sync(ctx, today)
    session, due = _publish_all(ctx, cards, today, meta)
    if error:
        return {"cards": len(cards), "due": len(due), "synced": False, "error": error}
    return {"cards": len(cards), "due": len(due), "added": added, "updated": updated, "synced": True}
