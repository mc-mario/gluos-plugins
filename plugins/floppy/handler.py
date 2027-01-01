"""Floppy in GlueOS: four assistant tools on the owner's Floppy (``lookup`` says whether a title
is in the history, ``recent`` lists what was finished lately, ``record`` marks one as completed and
``plan`` puts one on the list of what to watch or play, FOL.6), the way back from ``record``
(``unrecord``, which core alone calls), its titles in the ``@`` menu while the owner writes, and a
film's card live in a note (PLG.61). No model calls.

**While the owner types** (``mentions``): one round of searches, one of states, in parallel, so the
menu waits on two round trips at most and nothing is written. Up to three titles, each with what
Floppy holds (``Film · 2024 · Watched 3 Mar 2024 · 9 / 10``), the card to place, and on the first
one that is not completed the two writing actions, ``plan`` and ``record``, each with its own
sign and Floppy's own words for what pressing it does. Opened in the bar with no words, up to five
titles being watched or played, then the ones finished last, drawn the same way. Nothing is offered
while Floppy has no address and token.

**The card** (view ``card``, the ``block`` trigger), placed from the menu or left in the note a
``record`` or ``plan`` was about (their answer's ``card``, FST.11; also when Floppy already held the
title): the poster, the title, ``kind · year``, the line of what Floppy holds and one press, *Mark
watched* or, once it is completed, *Change rating* beside *Open in Floppy*, drawn from
``schemas/catalog.json`` alone as ``docs/mockups/plugin-at-and-block.html`` draws it. Every placed card is drawn again after this
plugin's own ``record`` and ``plan``, after one of a card's buttons and every six hours, so a
change made inside Floppy itself reaches the note.

**The head of a note** (slot ``object.head``, PLG.70), as ``plugins/trakt`` puts it, and only for a
title whose card has its picture: ``record`` and ``plan`` keep the title they answered a card for
(``asked``), the block of it drawn within ``ASKED_SECONDS`` claims its note's head (``heads``)
unless the note has one, it is drawn with the block, and it goes once the note no longer holds a
block of its title. One another plugin holds is left alone, and logged.

A title is never guessed, in the menu as in the tools: an entry's actions and a card both carry the
catalog's own ``source`` and ``media_id``, the one the owner picked, so a press acts on that title
and on no other.

Floppy (a Yamtrack fork) documents its API at ``<base_url>/api/openapi.yaml``:

- ``GET /api/v1/search/<media_type>/?search=`` (scope ``catalog:read``) hands the words to the
  catalog (TMDB, IGDB). Only a title that equals exactly one result (after the year, when given) is
  read or recorded: anything else is said in ``done``, never guessed.
- ``GET /api/v1/media/<media_type>/<source>/<media_id>/state/`` (``watchlist:read``) answers
  ``tracked`` and every consumption of the title, each with ``status`` (0 Planning, 1 In progress,
  2 Paused, 3 Completed, 4 Dropped), ``score`` on the 0-10 scale, ``start_date`` and ``end_date``.
  A film play that a media server reported has no status and an ``end_date``: Floppy's own lists
  show it as Completed, and so does this file.
- ``GET /api/v1/media/<media_type>/?status=3&sort=end_date&direction=desc`` is one kind's completed
  list, newest first, with the title, its release date, the score and the end date. It is the only
  list with the score; each row carries the whole catalog entry, hence ``MAX_BYTES``.
- ``GET /api/v1/info/`` names the server's timezone. Floppy stores a day as that zone's midnight
  and answers in UTC, so every date is read back in that zone (UTC when it names none).
- ``POST /api/v1/media/<media_type>/`` (``watchlist:write``) adds one consumption with ``status``
  3, ``score`` and ``end_date`` (``record``), or ``status`` 0 (``plan``). The ``Idempotency-Key``
  is the body's hash, which covers a capture tried again within Floppy's 24 hours.
- ``PATCH /api/v1/media/<media_type>/<source>/<media_id>/history/<consumption_id>/``
  (``updateMediaConsumption``) changes one exact entry: ``record`` on a planned title marks that
  same entry completed, with its ``score`` and ``end_date``, rather than adding a second.

When no title equals the owner's words ("Dune 3" is "Dune: Part Three" there), nothing changes and
the answer carries ``candidates``, the closest titles Floppy has. The assistant, which may know
which one is meant, names it in ``catalog_title`` in another call. A search that leaves room for
more candidates is made once more without its last word ("Dune").

A ``record`` or ``plan`` that found no single title to act on also answers ``not_done``, the
arguments that name what the owner meant, so the note keeps only the line of the call that did it.

``record`` reads the state first. A title already completed is not recorded again, and ``done``
says so. A completion Floppy holds without an ``end_date`` may be the same viewing, so it always
counts as one; with dated completions only, a capture on a day none of them ended on is a rewatch.
A rating given for a completion that has none is added to it; one it has is replaced only with
``replace_rating``.

``plan`` adds nothing for a title Floppy already holds as planned, in progress or completed, and
``done`` says what it holds.

Only ``record``, ``plan`` and ``unrecord`` change anything, so only they ask ``ctx.gate`` for
``floppy_record``, before any request; the two reads work whatever that class is set to. A failure
only the owner can fix (address, token, Floppy down) raises, without the token in its words.

``record`` says how it is taken back (PLG.64): its answer's ``undo`` names ``unrecord`` and the one
consumption it changed. ``unrecord`` is ``undo_only``, so the assistant is never offered it; core
calls it for Undo on the note's line. An entry ``record`` added goes
(``DELETE .../history/<id>/``, ``destroyMediaConsumption``, which answers 204 with no body); one it
changed is patched back to the ``status``, ``score`` and ``end_date`` it held. A gate that no
longer allows a write raises, so the line says it was not taken back and keeps its Undo.
"""

import hashlib
import json
import logging
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

ID = "floppy"
CLASS = "floppy_record"
MEDIA = {"film": "movie", "series": "tv", "game": "game"}
KINDS = {"film": "Film", "series": "Series", "game": "Game"}
STATUS = {0: "planning", 1: "in progress", 2: "paused", 3: "completed", 4: "dropped"}
PLANNING, IN_PROGRESS, COMPLETED = 0, 1, 3
READS = ("lookup", "recent")  # anything else changes Floppy, so it asks the gate first
UNRECORD = "unrecord"  # the way back from record, which core calls for Undo (PLG.64)
DID = {"lookup": "found", "plan": "planned", "record": "recorded"}
RECENT_DEFAULT = 10
CANDIDATES = 5
TIMEOUT_SECONDS = 10
CHECK_TIMEOUT = 6  # the settings page's check: one call, well under the server's 15 s
MAX_BYTES = 8_000_000  # a completed list of 30 series is about 1 MB
VIEW = "card"
ASKED, HEADS = "asked", "heads"
ASKED_SECONDS = 3600  # a run's card reaches its note well within it: an older one was no run's
HEADS_MAX = 200  # query_records' own cap
MARK, ASK_RATING, RATE = "mark-done", "change-rating", "rate"
RATINGS = range(1, 11)
ENTRIES = 3
LATELY = 5  # opened in the bar with no words: the most a mentions answer may hold
MENTION_SECONDS = 0.9  # two rounds inside GLUEOS_MENTIONS_TIMEOUT_SEC (2 s), which drops us
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")  # fmt: skip


log = logging.getLogger(f"glueos.plugins.{ID}")


class FloppyError(Exception):
    """Floppy could not be reached or refused the request, or a press did not say what it was
    about; the message is in plain words."""

    for_owner = True  # they are the owner's words: the plugin page and a failed Undo show them


class TokenRefused(FloppyError):
    """Floppy answered and refused the token (or it lacks a scope the call needs)."""


class Unreachable(FloppyError):
    """Nothing answered at the address, or what answered is not Floppy (not JSON, no such path)."""


class NoSuchPath(FloppyError):
    """Floppy, or what answers at the address, has nothing at that path (404)."""


class Fenced(FloppyError):
    """Gluos kept the plugin from the address (its 403 says ``X-Gluos-Refused``): the plugin's
    network permission, not the address or the token."""


def handle(ctx, trigger, payload):
    """Every trigger: an assistant tool, the entries offered while the owner writes, the card of a
    block placed in a note, a press on one of its buttons, and the cron that keeps them true."""
    where = trigger["type"]
    if where == "check":  # the settings page, settings typed or saved: reads only
        return check(ctx)
    if where == "mentions":
        return mentions(ctx, payload)
    if where == "block":
        return draw_block(ctx, payload)
    if where == "cron":
        return keep_cards(ctx)
    if where == "action":
        return pressed(ctx, trigger["id"], payload)
    return called(ctx, trigger["name"], payload)


def called(ctx, tool, payload):
    """One of the four assistant tools, or the way back from ``record`` that core alone calls."""
    if tool == UNRECORD:
        return unrecord(ctx, payload)
    if tool not in READS:
        refused = _refused(ctx, tool, payload["title"])
        if refused is not None:
            return refused
    floppy = _floppy(ctx)
    if tool == "recent":
        return recent(floppy, payload)
    media_type, year = MEDIA[payload["kind"]], payload.get("year")
    title = payload.get("catalog_title", payload["title"])
    found = _search(floppy, media_type, title)
    matches = _matches(found, title, year)
    fewer = " ".join(title.split()[:-1])
    if not matches and fewer and len(found) < CANDIDATES:
        found += [r for r in _search(floppy, media_type, fewer) if r not in found]
        matches = _matches(found, title, year)
    if not matches and found:
        answer = {**_closest(found, title, year, payload["kind"]), DID[tool]: False}
    else:
        act = {"lookup": lookup, "plan": plan}.get(tool, record)
        answer = act(floppy, payload, media_type, matches)
    if tool not in READS and len(matches) != 1:
        answer["not_done"] = [k for k in ("kind", "title", "year") if k in payload]
    if tool not in READS and len(matches) == 1 and _plain(title) != _plain(payload["title"]):
        answer["done"] += f", from {payload['title']}"
    if tool not in READS and len(matches) == 1:
        params = _card_params(payload["kind"], matches[0])
        answer["card"] = {"view": VIEW, "label": params["title"][:200], "params": params}
        if "image" in params:  # a head without its picture is not worth the place
            ctx.put_record(ASKED, {"params": params, "at": ctx.at.isoformat()},
                           record_id=f"{ID}:asked:{_title_key(params)}")  # fmt: skip
    if answer.get("planned") or answer.get("recorded"):
        _redraw(ctx, floppy)  # what the owner has placed in a note now says what Floppy holds
    return answer


def mentions(ctx, payload):
    """``{entries}`` for the words the owner is typing: up to three of Floppy's titles, each with
    what Floppy holds of it, the card to place, and, on the first one that is not completed, what
    the owner may do with it from the menu. Nothing is offered while Floppy is not set up."""
    words = payload["q"].strip()
    if not _set_up(ctx):
        return {"entries": []}
    floppy = _floppy(ctx)
    if not words:
        try:
            return {"entries": _lately(floppy)}
        except FloppyError:
            return {"entries": []}  # opened with no words: quiet, never the owner's problem
    found = _ranked(_searches(floppy, words), words)[:ENTRIES]
    if not found:
        return {"entries": []}
    zone, states = _states(floppy, found)
    entries, offered = [], False
    for (kind, result), consumptions in zip(found, states, strict=True):
        held = _held(consumptions, zone)
        params = _card_params(kind, result)
        entry = {
            "id": f"{kind}:{params['source']}:{params['media_id']}",
            "title": result["title"],
            "subtitle": _subtitle(kind, params, held, zone),
            "place": {"label": "Place its card", "view": VIEW, "params": params},
        }
        if "image" in params:
            entry["image"] = params["image"]
        if not offered and held["status"] != "completed":
            entry["actions"], offered = _offered(kind, held, params), True
        entries.append(entry)
    return {"entries": entries}


def _lately(floppy):
    """Opened in the bar with no words: what is being watched or played (in progress, the one
    moved last first), then what was finished last, up to ``LATELY`` entries, each as the words'
    answer draws it. One round: each kind's two lists and the server's zone, in parallel."""
    asks = [(kind, status) for kind in MEDIA for status in (IN_PROGRESS, COMPLETED)]
    with ThreadPoolExecutor(max_workers=len(asks) + 1) as pool:
        zone = pool.submit(_zone, floppy, MENTION_SECONDS)
        lists = [pool.submit(_listed, floppy, kind, status) for kind, status in asks]
        zone, rows = zone.result(), [listed.result() for listed in lists]
    going, done = [], []
    for (kind, status), listed in zip(asks, rows, strict=True):
        for row in listed:
            (going if status == IN_PROGRESS else done).append((kind, row))
    going.sort(key=lambda it: _when(it[1].get("progressed_at") or it[1].get("updated_at"))
               or datetime.min.replace(tzinfo=UTC), reverse=True)  # fmt: skip
    done.sort(key=lambda it: _ended(it[1]), reverse=True)
    entries, seen, offered = [], set(), False
    for kind, row in going + done:
        item = row["item"]
        year = str(item.get("release_datetime"))[:4]
        params = _card_params(kind, {**item, "year": int(year) if year.isdigit() else None})
        key = f"{kind}:{params['source']}:{params['media_id']}"
        if key in seen:
            continue
        seen.add(key)
        if _completed(row):
            held = {"status": "completed", "day": _day(row.get("end_date"), zone),
                    "rating": row["score"] if _number(row.get("score")) else None}  # fmt: skip
        else:
            held = {"status": STATUS[IN_PROGRESS]}
        entry = {"id": key, "title": item["title"], "subtitle": _subtitle(kind, params, held, zone),
                 "place": {"label": "Place its card", "view": VIEW, "params": params}}  # fmt: skip
        if "image" in params:
            entry["image"] = params["image"]
        if not offered and held["status"] != "completed":
            entry["actions"], offered = _offered(kind, held, params), True
        entries.append(entry)
        if len(entries) == LATELY:
            break
    return entries


def _listed(floppy, kind, status):
    """One kind's list of titles with ``status``, the newest first where Floppy sorts by end."""
    asked = {"status": status, "limit": LATELY}
    if status == COMPLETED:
        asked |= {"sort": "end_date", "direction": "desc"}
    path = f"/api/v1/media/{MEDIA[kind]}/?{urllib.parse.urlencode(asked)}"
    listed = _call(floppy, "GET", path, timeout=MENTION_SECONDS)
    results = listed.get("results") if isinstance(listed, dict) else None
    if not isinstance(results, list):
        raise FloppyError("Floppy answered a list with something unexpected")
    return [r for r in results if isinstance(r, dict) and isinstance(r.get("item"), dict)
            and isinstance(r["item"].get("title"), str) and r["item"].get("source")
            and r["item"].get("media_id") is not None]  # fmt: skip


def _searches(floppy, words):
    """The three catalogs asked at once: ``[(kind, place in its own list, result)]``."""
    ask = lambda kind: _search(floppy, MEDIA[kind], words, MENTION_SECONDS)  # noqa: E731
    with ThreadPoolExecutor(max_workers=len(MEDIA)) as pool:
        found = list(pool.map(ask, MEDIA))
    return [(kind, place, result)
            for kind, results in zip(MEDIA, found, strict=True)
            for place, result in enumerate(results)]  # fmt: skip


def _ranked(found, words):
    """What to offer, best first: a title called exactly that, then one starting with the words,
    each catalog's own order within, films before series before games."""
    plain, kinds = _plain(words), list(MEDIA)

    def rank(item):
        kind, place, result = item
        title = _plain(result["title"])
        return (title != plain, not title.startswith(plain), place, kinds.index(kind))

    return [(kind, result) for kind, _, result in sorted(found, key=rank)]


def _states(floppy, found):
    """The server's zone and each title's history, asked for together: one round of requests."""
    with ThreadPoolExecutor(max_workers=len(found) + 1) as pool:
        zone = pool.submit(_zone, floppy, MENTION_SECONDS)
        held = [pool.submit(_consumptions, floppy, MEDIA[kind], result, MENTION_SECONDS)
                for kind, result in found]  # fmt: skip
        return zone.result(), [h.result() for h in held]


def _held(consumptions, zone):
    """What Floppy holds of a title: its ``status`` (completed, planned, Floppy's own word for
    what else it is tracking, or none), the ``day`` it was finished or put on the list, and the
    ``rating`` it was given."""
    seen = sorted([c for c in consumptions if _completed(c)], key=_ended)
    if seen:
        scores = [c["score"] for c in consumptions if _number(c.get("score"))]
        return {"status": "completed", "day": _day(seen[-1].get("end_date"), zone),
                "rating": scores[-1] if scores else None}  # fmt: skip
    planned = [c for c in consumptions if c.get("status") == PLANNING]
    if planned:
        return {"status": "planned", "day": _added(sorted(planned, key=_ended)[-1], zone)}
    if consumptions:
        last = sorted(consumptions, key=_ended)[-1].get("status")
        return {"status": STATUS.get(last, "tracked") if _number(last) else "tracked"}
    return {"status": "none"}


def _subtitle(kind, params, held, zone):
    """The entry's quiet line: ``Film · 2024 · Watched 3 Mar 2024 · 9 / 10``."""
    year = [str(params["year"])] if "year" in params else []
    return " · ".join([KINDS[kind], *year, _state_words(kind, held, zone)])


def _state_words(kind, held, zone, bold=False):
    """What Floppy holds, in the owner's words, as the menu and the card's own line say it."""
    status = held["status"]
    if status == "completed":
        said = _finished(kind).capitalize()
        if held.get("day"):
            said += f" {_said_day(held['day'], zone)}"
        if held.get("rating") is not None:
            rated = _rating(held["rating"])
            said += f" · **{rated}**" if bold else f" · {rated}"
        return said
    if status == "planned":
        since = f" since {_said_day(held['day'], zone)}" if held.get("day") else ""
        return f"On your list{since}"
    if status == "none":
        return "Not in your Floppy"
    return status.capitalize()


def _offered(kind, held, params):
    """What the owner may do from the menu with the first title that is not completed, each with
    its own sign and Floppy's own words for it ({entry} is where the title goes)."""
    doing = "play" if kind == "game" else "watch"
    offered = []
    if held["status"] == "none":
        offered.append({"action": "plan", "label": f"Plan to {doing}", "icon": "bookmark",
                        "says": "and put {entry} on your list", "input": params})  # fmt: skip
    offered.append({"action": "record", "label": f"Mark {_finished(kind)}", "detail": "Today",
                    "icon": "check-circle", "says": f"and mark {{entry}} {_finished(kind)}",
                    "input": params})  # fmt: skip
    return offered


def _card_params(kind, result):
    """What a card is drawn from and what a press acts on: the catalog's own entry, the one the
    owner picked, so nothing is ever looked up again from words."""
    params = {"kind": kind, "source": result["source"], "media_id": str(result["media_id"]),
              "title": result["title"]}  # fmt: skip
    if isinstance(result.get("year"), int):
        params["year"] = result["year"]
    image = result.get("image")
    if isinstance(image, str) and image.startswith("https://") and len(image) <= 2048:
        params["image"] = image
    return params


def pressed(ctx, action, payload):
    """A press: on an entry of the ``@`` menu, or on one of a card's own buttons."""
    if action in ("plan", "record"):
        return wrote(ctx, action, payload)
    return card_pressed(ctx, action, payload)


def wrote(ctx, action, payload):
    """*Plan to watch* or *Mark watched*, pressed on an entry while the owner writes: the entry's
    own input says which title, so nothing is matched from the line's words."""
    params = _asked(payload.get("input"))
    refused = _refused(ctx, action, params["title"])
    if refused is not None:
        return refused
    return _act(ctx, _floppy(ctx), action, params)


def card_pressed(ctx, action, payload):
    """A card's own button. It names its block, and the title comes from that block's params."""
    block = _placed(ctx, payload.get("block"))
    if block is None:
        return {"done": "That film card is no longer in the note"}
    params, floppy = block["params"], _floppy(ctx)
    if action == ASK_RATING:
        _draw(ctx, floppy, block, asking=True)
        return {"done": f"Asked what you give {params['title']}"}
    rating = payload.get("rating")
    if action == RATE and rating not in RATINGS:
        raise FloppyError("A rating is one of the ten numbers on the card")
    refused = _refused(ctx, "record", params["title"])
    if refused is not None:
        _draw(ctx, floppy, block)  # so a card that was asking for a rating stops asking
        return refused
    return _act(ctx, floppy, action, params, rating)


def _act(ctx, floppy, action, params, rating=None):
    """``plan``, ``record`` (today) or a new ``rate`` on the title the press named, and then every
    card this plugin has placed drawn again from what Floppy holds now."""
    media_type = MEDIA[params["kind"]]
    match = {key: params[key] for key in ("source", "media_id", "title")}
    if "year" in params:
        match["year"] = params["year"]
    asked = {"kind": params["kind"], "title": params["title"]}
    if action == "plan":
        answer = plan(floppy, asked, media_type, [match])
    elif action == RATE:  # the rating of the completion Floppy already holds, not a new viewing
        asked["rating"], asked["replace_rating"] = rating, True
        answer = record(floppy, asked, media_type, [match])
    else:
        asked["date"] = _today(floppy)
        answer = record(floppy, asked, media_type, [match])
    if answer.get("planned") or answer.get("recorded"):
        _redraw(ctx, floppy)
    return answer


def draw_block(ctx, payload):
    """The ``block`` trigger: the card of a block just placed in a note, or asked to draw again."""
    if not _set_up(ctx):
        return {"done": "Floppy has no address and token in this connector's settings"}
    block = {key: payload[key] for key in ("object_id", "block_id", "params")}
    heads = _heads(ctx)
    if _was_asked(ctx, block["params"]) and block["object_id"] not in heads:
        heads[block["object_id"]] = ctx.put_record(
            HEADS, {"object_id": block["object_id"], "params": block["params"]},
            target_object_id=block["object_id"], record_id=f"{ID}:head:{block['object_id']}",
        )  # fmt: skip
    _draw(ctx, _floppy(ctx), block, heads=heads)
    return {"done": f"Drew the card of {payload['params']['title']}"}


def keep_cards(ctx):
    """The cron, every six hours: a change made inside Floppy itself reaches the cards in notes."""
    if not _set_up(ctx):
        return {"done": "Floppy has no address and token in this connector's settings"}
    drew, kept = _redraw(ctx, _floppy(ctx))
    said = "one film card" if drew == 1 else f"{drew} film cards"
    return {"done": f"Drew {said} again", "drew": drew, "kept": kept}


def _redraw(ctx, floppy):
    """Every card this plugin has placed, drawn again. One that Floppy cannot answer for keeps the
    drawing it has rather than failing what has already been done."""
    placed, heads = ctx.blocks(VIEW), _heads(ctx)
    _drop_heads(ctx, placed, heads)
    if not placed:
        return 0, 0
    zone, drew = _zone(floppy), 0
    for block in placed:
        try:
            _draw(ctx, floppy, block, zone=zone, heads=heads)
            drew += 1
        except FloppyError:
            pass
    return drew, len(placed) - drew


def _draw(ctx, floppy, block, zone=None, asking=False, heads=None):
    """One placed block, filled with the card of what Floppy holds of its title now, and its
    note's head with the same card when the head holds that title."""
    params, object_id = block["params"], block["object_id"]
    zone = _zone(floppy) if zone is None else zone
    held = _held(_consumptions(floppy, MEDIA[params["kind"]], params), zone)
    drawn = _card(params, held, zone, block["block_id"], asking,
                  ctx.config["base_url"].rstrip("/"))  # fmt: skip
    ctx.publish_surface(
        "object.block",
        drawn,
        surface_id=f"plugin:{ID}:object.block:{block['block_id']}",
        target_object_id=object_id,
    )
    heads = _heads(ctx) if heads is None else heads
    head = heads.get(object_id)
    if head is None or _title_key(head.data["params"]) != _title_key(params):
        return
    try:
        ctx.publish_surface("object.head", drawn, surface_id=_head_id(object_id),
                            target_object_id=object_id)  # fmt: skip
    except ctx.HeadTaken as taken:  # the first to publish keeps the place
        log.info("left the head of a note alone: %s", taken)
        ctx.delete_record(HEADS, head.id)
        del heads[object_id]


def _heads(ctx):
    """The notes whose head this plugin holds, each with the record of the title it shows."""
    return {row.data["object_id"]: row for row in ctx.query_records(HEADS, limit=HEADS_MAX)}


def _drop_heads(ctx, placed, heads):
    """Take down each head whose note no longer holds a block of its title."""
    named = {(b["object_id"], _title_key(b["params"])) for b in placed}
    for object_id, head in list(heads.items()):
        if (object_id, _title_key(head.data["params"])) not in named:
            ctx.remove_surface(_head_id(object_id))
            ctx.delete_record(HEADS, head.id)
            del heads[object_id]


def _was_asked(ctx, params):
    """Whether a ``record`` or ``plan`` answered a card of this title lately; the ask is used up,
    and those of runs whose card never reached a note are dropped."""
    asked, key = False, f"{ID}:asked:{_title_key(params)}"
    for row in ctx.query_records(ASKED, limit=HEADS_MAX):
        fresh = ctx.at - datetime.fromisoformat(row.data["at"]) < timedelta(seconds=ASKED_SECONDS)
        if row.id == key:
            asked = fresh
        if row.id == key or not fresh:
            ctx.delete_record(ASKED, row.id)
    return asked


def _title_key(params):
    return f"{params['kind']}-{params['source']}-{params['media_id']}"


def _head_id(object_id):
    return f"plugin:{ID}:object.head:{object_id}"


def _card(params, held, zone, block_id, asking, base):
    """The drawing, from ``schemas/catalog.json`` alone: the poster, the title, ``kind · year``,
    the line of what Floppy holds and the one press the card offers. Floppy's own name beside it
    is the client's chrome, so the card draws no attribution of its own."""
    kind, press = params["kind"], {"block": block_id}
    done = held["status"] == "completed"
    sign = {"completed": "check", "planned": "bookmark"}.get(held["status"], "film")
    about = [KINDS[kind], *([str(params["year"])] if "year" in params else [])]
    below = _ratings(press) if asking else _buttons(kind, done, press, base)
    poster = [] if "image" not in params else [
        {"id": "poster", "component": "Image", "url": params["image"], "variant": "poster",
         "fit": "contain", "description": params["title"]},
    ]  # fmt: skip
    return [
        {"id": "root", "component": "Row", "children": [c["id"] for c in poster] + ["info"],
         "align": "start", "gap": "medium"},
        *poster,
        {"id": "info", "component": "Column", "children": ["head", "state", below[0]["id"]],
         "gap": "small", "weight": 4},
        {"id": "head", "component": "Column", "children": ["title", "about"], "gap": "tight"},
        {"id": "title", "component": "Text", "variant": "title", "text": params["title"]},
        {"id": "about", "component": "Text", "variant": "caption", "text": " · ".join(about)},
        {"id": "state", "component": "Row", "children": ["sign", "holds"], "gap": "tight",
         "align": "center"},
        {"id": "sign", "component": "Icon", "name": sign, **({"tone": "done"} if done else {})},
        {"id": "holds", "component": "Text", "text": _state_words(kind, held, zone, bold=True)},
        *below,
    ]  # fmt: skip


def _buttons(kind, done, press, base):
    """The card's one press, and Floppy's own page beside it."""
    label = "Change rating" if done else f"Mark {_finished(kind)}"
    event = {"event": {"name": f"{ID}.{ASK_RATING if done else MARK}", "context": press}}
    button = {"id": "act", "component": "Button", "child": "act_label", "action": event}
    if not done:  # the one filled button of the card (UI_GUIDELINES.md 2.9)
        button["variant"] = "primary"
    return [
        {"id": "acts", "component": "Row", "children": ["act", "open"], "gap": "small",
         "align": "center"},
        button,
        {"id": "act_label", "component": "Text", "text": label},
        {"id": "open", "component": "Button", "variant": "borderless", "child": "open_label",
         "address": base},
        {"id": "open_label", "component": "Text", "text": "Open in Floppy"},
    ]  # fmt: skip


def _ratings(press):
    """*Change rating*, pressed: the ten numbers, as the card asks for one."""
    drawn = [
        {"id": "acts", "component": "Column", "gap": "tight", "children": ["rate_label", "rates"]},
        {"id": "rate_label", "component": "Text", "variant": "caption", "text": "Rate it"},
        {"id": "rates", "component": "Row", "gap": "small", "align": "center",
         "children": [f"r{n}" for n in RATINGS]},
    ]  # fmt: skip
    for number in RATINGS:
        event = {"event": {"name": f"{ID}.{RATE}", "context": {**press, "rating": number}}}
        drawn.append({"id": f"r{number}", "component": "Button", "child": f"r{number}_label",
                      "action": event})  # fmt: skip
        drawn.append({"id": f"r{number}_label", "component": "Text", "text": str(number)})
    return drawn


def _placed(ctx, block_id):
    """The card the press came from, among the ones this plugin has placed; ``None`` once the
    owner has taken it out of the note."""
    if not isinstance(block_id, str):
        return None
    return next((b for b in ctx.blocks(VIEW) if b["block_id"] == block_id), None)


def _asked(given):
    """The entry's own input, as it comes back from a client: the title it named, or nothing."""
    if not isinstance(given, dict) or given.get("kind") not in MEDIA:
        raise FloppyError("That entry does not say which title it is about")
    params = {"kind": given["kind"]}
    for key in ("source", "media_id", "title"):
        value = given.get(key)
        if not isinstance(value, str) or not value:
            raise FloppyError("That entry does not say which title it is about")
        params[key] = value
    if isinstance(given.get("year"), int):
        params["year"] = given["year"]
    return params


def _refused(ctx, doing, title):
    """``None`` while Autonomy allows a write to Floppy, else the answer that says it did not."""
    verdict = ctx.gate(CLASS).verdict
    if verdict == "allow":
        return None
    why = "is turned off" if verdict == "deny" else "asks first"
    said = f"Floppy record {why} in Autonomy"
    if doing == "plan":
        return {"done": f"Didn't add {title} to your Floppy list: {said}", "planned": False}
    return {"done": f"Didn't record {title} in Floppy: {said}", "recorded": False}


def _set_up(ctx):
    """Whether the owner has given Floppy's address and token."""
    return bool(ctx.config.get("base_url")) and bool(ctx.config.get("token"))


def _floppy(ctx):
    return (ctx.config["base_url"].rstrip("/"), ctx.config["token"])


def _today(floppy):
    return datetime.now(_zone(floppy)).date().isoformat()


def _said_day(day, zone):
    """A day in the owner's words: *today*, *14 Nov* this year, *3 Mar 2024* before it."""
    on, today = date.fromisoformat(day), datetime.now(zone).date()
    if on == today:
        return "today"
    said = f"{on.day} {MONTHS[on.month - 1]}"
    return said if on.year == today.year else f"{said} {on.year}"


def _rating(score):
    """Floppy's 0 to 10, as the owner reads it: ``9 / 10``, ``8,5 / 10``."""
    return f"{score:g}".replace(".", ",") + " / 10"


def _added(consumption, zone):
    """The day a title went on the list."""
    for key in ("start_date", "created", "created_at"):
        day = _day(consumption.get(key), zone)
        if day is not None:
            return day
    return None


def record(floppy, payload, media_type, matches):
    if len(matches) != 1:
        return {"done": f"Didn't record {payload['title']} in Floppy: {_unmatched(matches)}",
                "recorded": False}  # fmt: skip
    (match,) = matches
    consumptions = _consumptions(floppy, media_type, match)
    seen = [c for c in consumptions if _completed(c)]
    if seen:
        zone, seen = _zone(floppy), sorted(seen, key=_ended)
        days = [_day(c.get("end_date"), zone) for c in seen]
        day = payload.get("date", days[-1])
        # an undated completion may be this same viewing; a date no completion ended on is a rewatch
        if None in days or day in days:
            day = day if day in days else None
            same = [c for c, ended in zip(seen, days, strict=True) if ended == day]
            return _rate(floppy, payload, media_type, match, same, day)
    body = {"source": match["source"], "media_id": match["media_id"], "status": COMPLETED}
    if "rating" in payload:
        body["score"] = payload["rating"]
    if "date" in payload:
        body["end_date"] = payload["date"]
    planned = [c for c in consumptions if c.get("status") == PLANNING and _id(c) is not None]
    if planned:  # it was on the list: that same entry is now completed
        held = planned[-1]
        entry = urllib.parse.quote(str(_id(held)), safe="")
        changes = {k: v for k, v in body.items() if k not in ("source", "media_id")}
        _call(floppy, "PATCH", f"{_title_path(media_type, match)}/history/{entry}/", changes)
        back = {key: held.get(key) for key in changes}
        undo = _way_back(payload, match, _id(held), back)
    else:
        made = _call(floppy, "POST", f"/api/v1/media/{media_type}/", body)
        undo = _way_back(payload, match, _id(made) if isinstance(made, dict) else None)
    answer = {"done": f"Marked {_named(match)} as {_finished(payload['kind'])} in Floppy",
              "recorded": True}  # fmt: skip
    return answer if undo is None else {**answer, "undo": undo}


def _rate(floppy, payload, media_type, match, same, day):
    """``{done, recorded}`` for a viewing Floppy already holds, as the completions ``same`` of
    ``day``: a rating is added when none of them has one, replaced only with ``replace_rating``."""
    rated = [c for c in same if _number(c.get("score"))]
    entry = (rated or same)[-1]
    held, rating = entry["score"] if rated else None, payload.get("rating")
    if rating is not None and rating != held and (held is None or payload.get("replace_rating")):
        path = f"{_title_path(media_type, match)}/history/{_id(entry)}/"
        _call(floppy, "PATCH", path, {"score": rating})
        said = (f"Added your rating of {rating:g} to {_named(match)}" if held is None
                else f"Changed your rating of {_named(match)} from {held:g} to {rating:g}")  # fmt: skip
        answer = {"done": f"{said} in Floppy", "recorded": True}
        undo = _way_back(payload, match, _id(entry), {"score": held})
        return answer if undo is None else {**answer, "undo": undo}
    dated = f" on {day}" if day is not None else ""
    kept = f" and keeps its rating of {held:g}" if rating not in (None, held) else ""
    already = f"{_named(match)} was already marked as {_finished(payload['kind'])}"
    return {"done": f"{already} in Floppy{dated}{kept}", "recorded": False}


def _way_back(payload, match, entry, back=None):
    """The ``undo`` a ``record`` answer carries (PLG.64): the one entry it changed, and what to
    put back on it; without ``back``, the entry is the one this call added and goes. ``None`` when
    Floppy did not say which entry it was, so the note offers no Undo rather than a wrong one."""
    if entry is None:
        return None
    args = {"kind": payload["kind"], "source": match["source"],
            "media_id": str(match["media_id"]), "title": _named(match), "entry": entry}  # fmt: skip
    return {"tool": UNRECORD, "args": args if back is None else {**args, "back": back}}


def unrecord(ctx, payload):
    """Take the owner's ``record`` back, on the one entry it changed: put that entry back as it
    was (``back``), or take it out when ``record`` added it. The title is never looked up again:
    the entry's own id is what is acted on. Raises when Autonomy does not allow a write to Floppy,
    so the note says it was not taken back and keeps its Undo."""
    verdict = ctx.gate(CLASS).verdict
    if verdict != "allow":
        why = "is turned off" if verdict == "deny" else "asks first"
        raise FloppyError(f"Floppy record {why} in Autonomy")
    floppy = _floppy(ctx)
    match = {"source": payload["source"], "media_id": payload["media_id"]}
    entry = urllib.parse.quote(str(payload["entry"]), safe="")
    path = f"{_title_path(MEDIA[payload['kind']], match)}/history/{entry}/"
    back = payload.get("back")
    if back is None:
        _call(floppy, "DELETE", path)
        said = f"Took {payload['title']} back out of your Floppy"
    else:
        _call(floppy, "PATCH", path, back)
        said = f"Put {payload['title']} back as it was in your Floppy"
    _redraw(ctx, floppy)
    return {"done": said}


def plan(floppy, payload, media_type, matches):
    """``{done, planned}``: the title on the owner's list of what to watch or play (status 0),
    unless Floppy already holds it as planned, in progress or completed."""
    if len(matches) != 1:
        return {"done": f"Didn't add {payload['title']} to your Floppy list:"
                        f" {_unmatched(matches)}", "planned": False}  # fmt: skip
    (match,) = matches
    held = _consumptions(floppy, media_type, match)
    if any(_completed(c) for c in held):
        said = f"already marked as {_finished(payload['kind'])}"
    elif any(c.get("status") == IN_PROGRESS for c in held):
        said = "already in progress"
    elif any(c.get("status") == PLANNING for c in held):
        said = "already on your list"
    else:
        body = {"source": match["source"], "media_id": match["media_id"], "status": PLANNING}
        _call(floppy, "POST", f"/api/v1/media/{media_type}/", body)
        what = "play" if payload["kind"] == "game" else "watch"
        return {"done": f"Added {_named(match)} to your Floppy list of what to {what}",
                "planned": True}  # fmt: skip
    return {"done": f"{_named(match)} is {said} in Floppy", "planned": False}


def lookup(floppy, payload, media_type, matches):
    """``{done, found, in_history}`` and, in the history, ``title`` and ``status`` with what Floppy
    holds of ``year``, ``rating``, ``started``, ``finished`` (the last completion) and ``times``
    it was completed."""
    if len(matches) != 1:
        return {"done": f"Couldn't look {payload['title']} up in Floppy: {_unmatched(matches)}",
                "found": False}  # fmt: skip
    (match,) = matches
    consumptions = sorted(_consumptions(floppy, media_type, match), key=_ended)
    if not consumptions:
        return {"done": f"{_named(match)} is not in your Floppy history", "found": True,
                "in_history": False}  # fmt: skip
    zone = _zone(floppy)
    seen = [c for c in consumptions if _completed(c)]
    last = (seen or consumptions)[-1]
    code = COMPLETED if seen else last.get("status")
    status = STATUS.get(code, "tracked") if _number(code) else "tracked"
    scores = [c["score"] for c in consumptions if _number(c.get("score"))]
    started = _day(last.get("start_date"), zone)
    finished = _day(last.get("end_date"), zone) if seen else None
    if not seen:
        said = status + (f", started on {started}" if started else "")
    else:
        said = _finished(payload["kind"]) + (f" {len(seen)} times" if len(seen) > 1 else "")
        if finished:
            said += f", last on {finished}" if len(seen) > 1 else f" on {finished}"
    if scores:
        said += f", rated {scores[-1]:g}"
    answer = {
        "found": True, "in_history": True, "title": match["title"], "year": match.get("year"),
        "status": status, "rating": scores[-1] if scores else None, "started": started,
        "finished": finished, "times": len(seen) or None,
    }  # fmt: skip
    return {"done": f"{_named(match)} is in Floppy: {said}",
            **{key: value for key, value in answer.items() if value is not None}}  # fmt: skip


def recent(floppy, payload):
    """``{done, items}``: the last titles completed, newest first, each ``{kind, title}`` with the
    ``year``, ``date`` and ``rating`` Floppy holds."""
    limit = payload.get("limit", RECENT_DEFAULT)
    asked = {"status": COMPLETED, "sort": "end_date", "direction": "desc", "limit": limit}
    if "since" in payload:
        asked["completed_date_from"] = payload["since"]
    rows = []
    for kind in [payload["kind"]] if "kind" in payload else list(MEDIA):
        path = f"/api/v1/media/{MEDIA[kind]}/?{urllib.parse.urlencode(asked)}"
        listed = _call(floppy, "GET", path)
        results = listed.get("results") if isinstance(listed, dict) else None
        if not isinstance(results, list):
            raise FloppyError("Floppy answered a list with something unexpected")
        for row in results:
            item = row.get("item") if isinstance(row, dict) else None
            if isinstance(item, dict) and isinstance(item.get("title"), str):
                rows.append((_ended(row), kind, item, row))
    rows = sorted(rows, key=lambda row: row[0], reverse=True)[:limit]
    zone = _zone(floppy) if rows else UTC
    items = []
    for _, kind, item, row in rows:
        year = str(item.get("release_datetime"))[:4]
        told = {"kind": kind, "title": item["title"], "year": int(year) if year.isdigit() else None,
                "date": _day(row.get("end_date"), zone),
                "rating": row["score"] if _number(row.get("score")) else None}  # fmt: skip
        items.append({key: value for key, value in told.items() if value is not None})
    since = f" since {payload['since']}" if "since" in payload else ""
    if not items:
        return {"done": f"Floppy holds nothing finished{since}", "items": []}
    count = "one" if len(items) == 1 else len(items)
    return {"done": f"Read the last {count} finished in Floppy{since}", "items": items}


def _title_path(media_type, match):
    source = urllib.parse.quote(match["source"], safe="")
    media_id = urllib.parse.quote(str(match["media_id"]), safe="")
    return f"/api/v1/media/{media_type}/{source}/{media_id}"


def _id(consumption):
    found = consumption.get("consumption_id")
    return found if isinstance(found, int) and not isinstance(found, bool) else None


def _consumptions(floppy, media_type, match, timeout=TIMEOUT_SECONDS):
    state = _call(floppy, "GET", f"{_title_path(media_type, match)}/state/", timeout=timeout)
    consumptions = state.get("consumptions") if isinstance(state, dict) else None
    if not isinstance(consumptions, list):
        raise FloppyError("Floppy answered a title's history with something unexpected")
    return [c for c in consumptions if isinstance(c, dict)]


def _completed(consumption):
    status = consumption.get("status")
    return status == COMPLETED or (status is None and bool(consumption.get("end_date")))


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _when(value):
    """Floppy's date-time as an aware one, or ``None``; one without an offset is taken as UTC."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _ended(consumption):
    """Sort key: when it ended, else when it was added; undated ones first."""
    for key in ("end_date", "created", "created_at"):
        moment = _when(consumption.get(key))
        if moment is not None:
            return moment
    return datetime.min.replace(tzinfo=UTC)


def _day(value, zone):
    moment = _when(value)
    return None if moment is None else moment.astimezone(zone).date().isoformat()


def _zone(floppy, timeout=TIMEOUT_SECONDS):
    try:
        return ZoneInfo(_call(floppy, "GET", "/api/v1/info/", timeout=timeout)["timezone"])
    except (FloppyError, KeyError, TypeError, ValueError, OSError):
        return UTC


def _search(floppy, media_type, words, timeout=TIMEOUT_SECONDS):
    query = urllib.parse.urlencode({"search": words, "limit": 20})
    found = _call(floppy, "GET", f"/api/v1/search/{media_type}/?{query}", timeout=timeout)
    results = found.get("results") if isinstance(found, dict) else None
    if not isinstance(results, list):
        raise FloppyError("Floppy answered a search with something unexpected")
    return [
        r for r in results
        if isinstance(r, dict) and isinstance(r.get("title"), str)
        and isinstance(r.get("source"), str) and isinstance(r.get("media_id"), (str, int))
    ]  # fmt: skip


def _closest(found, title, year, kind):
    """``{done, candidates}``: the first results in Floppy's own order, those of ``year`` ahead."""
    near = sorted(found, key=lambda r: year is not None and r.get("year") != year)[:CANDIDATES]
    named = ", ".join(_named(r) for r in near[:3])
    are = "closest is" if len(near) == 1 else "closest are"
    asked = _named({"title": title, "year": year})
    return {
        "done": f"Nothing in Floppy is called {asked}: the {are} {named}",
        "candidates": [
            {"title": r["title"], "kind": kind}
            | ({"year": r["year"]} if isinstance(r.get("year"), int) else {})
            for r in near
        ],
    }


def _matches(found, title, year):
    exact = [r for r in found if _plain(r["title"]) == _plain(title)]
    if year is not None:
        exact = [r for r in exact if r.get("year") == year]
    return exact


def _unmatched(matches):
    if not matches:
        return "no title there matches it"
    named = ", ".join(_named(m) for m in matches[:3])
    return f"several titles match ({named}); a year would tell"


def _named(result):
    year = result.get("year")
    return f"{result['title']} ({year})" if isinstance(year, int) else result["title"]


def _finished(kind):
    return "played" if kind == "game" else "watched"


def _plain(text):
    folded = unicodedata.normalize("NFKD", text).casefold()
    kept = "".join(c for c in folded if c.isalnum() or c.isspace())
    return " ".join(kept.split())


def _call(floppy, method, path, body=None, timeout=TIMEOUT_SECONDS):
    base, token = floppy
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = hashlib.sha256(path.encode() + data).hexdigest()
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES)
    except urllib.error.HTTPError as error:
        if error.code == 403 and error.headers and error.headers.get("X-Gluos-Refused"):
            raise Fenced(
                "Gluos kept the plugin from Floppy: allow your network on the plugin's page"
            ) from None
        if error.code in (401, 403):
            raise TokenRefused("Floppy refused the token in this connector's settings") from None
        if error.code == 404:
            raise NoSuchPath("Floppy answered 404") from None
        raise FloppyError(f"Floppy answered {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise Unreachable("Floppy could not be reached at the address in the settings") from None
    if not raw.strip():
        return None  # a delete answers 204 with no body
    try:
        return json.loads(raw)
    except ValueError:
        raise Unreachable("Floppy answered with something that is not JSON") from None


# --- the settings page's check ---

NO_ADDRESS = "Write the address where you open Floppy, such as http://192.168.1.20:8000."
NO_TOKEN = "Write an API token of Floppy. It is made in Floppy under Settings › Access & Tokens."
TOKEN_REFUSED = (
    "Floppy doesn't take this token. Make a new one in Floppy under Settings › Access & Tokens,"
    " with the watchlist and catalog scopes."
)
FENCED = "Gluos keeps it from your network: allow it on this page"
NOTHING = (
    "Nothing answers at this address, or it isn't Floppy. Check the address you open it at and"
    " that it is running. If Gluos runs in Docker, localhost isn't your computer."
)


def check(ctx):
    """The settings page's check (PST.13): one part, the ``floppy`` group's, from one cheap call
    (the completed films, one row, for their count) with a short timeout; a problem under the
    setting at fault. Floppy names no account to a token, so it says what the call counted.
    Reads only, and its words never carry the token or the address."""
    part = {"id": "floppy", "title": "Floppy", "ok": False}
    if not str(ctx.config.get("base_url") or "").strip():
        return {"parts": [{**part, "says": "No address"}],
                "problems": [{"key": "base_url", "message": NO_ADDRESS}]}  # fmt: skip
    if not str(ctx.config.get("token") or "").strip():
        return {"parts": [{**part, "says": "No token"}],
                "problems": [{"key": "token", "message": NO_TOKEN}]}  # fmt: skip
    asked = urllib.parse.urlencode({"status": COMPLETED, "limit": 1})
    try:
        path = f"/api/v1/media/movie/?{asked}"
        listed = _call(_floppy(ctx), "GET", path, timeout=CHECK_TIMEOUT)
        if not isinstance(listed, dict) or not isinstance(listed.get("results"), list):
            raise Unreachable("Floppy answered with something unexpected")
    except TokenRefused:
        return {"parts": [{**part, "says": "It doesn't take the token"}],
                "problems": [{"key": "token", "message": TOKEN_REFUSED}]}  # fmt: skip
    except (Unreachable, NoSuchPath):  # no answer, not JSON, no such path: not Floppy
        return {"parts": [{**part, "says": "Nothing answers"}],
                "problems": [{"key": "base_url", "message": NOTHING}]}  # fmt: skip
    except Fenced:
        return {"parts": [{**part, "says": FENCED}]}
    except FloppyError:  # busy or failing: no setting is at fault
        return {"parts": [{**part, "says": "It answers with an error: try again in a while"}]}
    pages = listed.get("pagination")
    total = pages.get("total") if isinstance(pages, dict) else None
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        says = f"Connected · {total} film{'' if total == 1 else 's'} watched"
    else:
        says = "Connected"
    return {"parts": [{**part, "ok": True, "says": says}]}
