"""Four assistant tools on the owner's Floppy: ``lookup`` says whether a title is in the history,
``recent`` lists what was finished lately, ``record`` marks one as completed and ``plan`` puts one
on the list of what to watch or play (FOL.6). No model calls.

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

Only ``record`` and ``plan`` change anything, so only they ask ``ctx.gate`` for ``floppy_record``,
before any request; the two reads work whatever that class is set to. A failure only the owner
can fix (address, token, Floppy down) raises, without the token in its words.
"""

import hashlib
import json
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

CLASS = "floppy_record"
MEDIA = {"film": "movie", "series": "tv", "game": "game"}
STATUS = {0: "planning", 1: "in progress", 2: "paused", 3: "completed", 4: "dropped"}
PLANNING, IN_PROGRESS, COMPLETED = 0, 1, 3
READS = ("lookup", "recent")  # anything else changes Floppy, so it asks the gate first
DID = {"lookup": "found", "plan": "planned", "record": "recorded"}
RECENT_DEFAULT = 10
CANDIDATES = 5
TIMEOUT_SECONDS = 10
MAX_BYTES = 8_000_000  # a completed list of 30 series is about 1 MB


class FloppyError(Exception):
    """Floppy could not be reached or refused the request; the message is in plain words."""


def handle(ctx, trigger, payload):
    tool = trigger["name"]
    if tool not in READS:
        verdict = ctx.gate(CLASS).verdict
        if verdict != "allow":
            why = "is turned off" if verdict == "deny" else "asks first"
            said = f"Floppy record {why} in Autonomy"
            if tool == "plan":
                return {"done": f"Didn't add {payload['title']} to your Floppy list: {said}",
                        "planned": False}  # fmt: skip
            return {"done": f"Didn't record {payload['title']} in Floppy: {said}",
                    "recorded": False}  # fmt: skip
    floppy = (ctx.config["base_url"].rstrip("/"), ctx.config["token"])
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
    return answer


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
        entry = urllib.parse.quote(str(_id(planned[-1])), safe="")
        changes = {k: v for k, v in body.items() if k not in ("source", "media_id")}
        _call(floppy, "PATCH", f"{_title_path(media_type, match)}/history/{entry}/", changes)
    else:
        _call(floppy, "POST", f"/api/v1/media/{media_type}/", body)
    return {"done": f"Marked {_named(match)} as {_finished(payload['kind'])} in Floppy",
            "recorded": True}  # fmt: skip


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
        return {"done": f"{said} in Floppy", "recorded": True}
    dated = f" on {day}" if day is not None else ""
    kept = f" and keeps its rating of {held:g}" if rating not in (None, held) else ""
    already = f"{_named(match)} was already marked as {_finished(payload['kind'])}"
    return {"done": f"{already} in Floppy{dated}{kept}", "recorded": False}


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


def _consumptions(floppy, media_type, match):
    state = _call(floppy, "GET", f"{_title_path(media_type, match)}/state/")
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


def _zone(floppy):
    try:
        return ZoneInfo(_call(floppy, "GET", "/api/v1/info/")["timezone"])
    except (FloppyError, KeyError, TypeError, ValueError, OSError):
        return UTC


def _search(floppy, media_type, words):
    query = urllib.parse.urlencode({"search": words, "limit": 20})
    found = _call(floppy, "GET", f"/api/v1/search/{media_type}/?{query}")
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


def _call(floppy, method, path, body=None):
    base, token = floppy
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = hashlib.sha256(path.encode() + data).hexdigest()
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_BYTES)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise FloppyError("Floppy refused the token in this connector's settings") from None
        raise FloppyError(f"Floppy answered {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise FloppyError("Floppy could not be reached at the address in the settings") from None
    try:
        return json.loads(raw)
    except ValueError:
        raise FloppyError("Floppy answered with something that is not JSON") from None
