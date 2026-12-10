"""Three assistant tools on the owner's Floppy: ``lookup`` says whether a title is in the history,
``recent`` lists what was finished lately, ``record`` marks one as completed. No model calls.

Floppy (a Yamtrack fork) documents its API at ``<base_url>/api/openapi.yaml``:

- ``GET /api/v1/search/<media_type>/?search=`` (scope ``catalog:read``) finds the title. Only one
  that matches exactly one result (after the year, when given) is read or recorded: anything else
  is said in ``done``, never guessed.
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
  3, ``score`` and ``end_date``. The ``Idempotency-Key`` is the body's hash, which covers a capture
  tried again within Floppy's 24 hours.

``record`` reads the state first. A title already completed is not recorded again, and ``done``
says so. A completion Floppy holds without an ``end_date`` may be the same viewing, so it always
counts as one; with dated completions only, a capture on a day none of them ended on is a rewatch.

Only ``record`` changes anything, so only it asks ``ctx.gate`` for ``floppy_record``, before any
request; the two reads work whatever that class is set to. A failure only the owner can fix
(address, token, Floppy down) raises, without the token in its words.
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
COMPLETED = 3
READS = ("lookup", "recent")  # anything else changes Floppy, so it asks the gate first
RECENT_DEFAULT = 10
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
            return {"done": f"Didn't record {payload['title']} in Floppy: Floppy record {why} in"
                            " Autonomy", "recorded": False}  # fmt: skip
    floppy = (ctx.config["base_url"].rstrip("/"), ctx.config["token"])
    if tool == "recent":
        return recent(floppy, payload)
    title, media_type = payload["title"], MEDIA[payload["kind"]]
    query = urllib.parse.urlencode({"search": title, "limit": 20})
    found = _call(floppy, "GET", f"/api/v1/search/{media_type}/?{query}")
    matches = _matches(found, title, payload.get("year"))
    return (lookup if tool == "lookup" else record)(floppy, payload, media_type, matches)


def record(floppy, payload, media_type, matches):
    if len(matches) != 1:
        return {"done": f"Didn't record {payload['title']} in Floppy: {_unmatched(matches)}",
                "recorded": False}  # fmt: skip
    (match,) = matches
    seen = [c for c in _consumptions(floppy, media_type, match) if _completed(c)]
    if seen:
        zone = _zone(floppy)
        days = [_day(c.get("end_date"), zone) for c in sorted(seen, key=_ended)]
        day = payload.get("date", days[-1])
        # an undated completion may be this same viewing; a date no completion ended on is a rewatch
        if None in days or day in days:
            already = f"{_named(match)} was already marked as {_finished(payload['kind'])}"
            dated = f" on {day}" if day is not None and day in days else ""
            return {"done": f"{already} in Floppy{dated}", "recorded": False}  # fmt: skip
    body = {"source": match["source"], "media_id": match["media_id"], "status": COMPLETED}
    if "rating" in payload:
        body["score"] = payload["rating"]
    if "date" in payload:
        body["end_date"] = payload["date"]
    _call(floppy, "POST", f"/api/v1/media/{media_type}/", body)
    return {"done": f"Marked {_named(match)} as {_finished(payload['kind'])} in Floppy",
            "recorded": True}  # fmt: skip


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


def _consumptions(floppy, media_type, match):
    source = urllib.parse.quote(match["source"], safe="")
    media_id = urllib.parse.quote(str(match["media_id"]), safe="")
    state = _call(floppy, "GET", f"/api/v1/media/{media_type}/{source}/{media_id}/state/")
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


def _matches(found, title, year):
    results = found.get("results") if isinstance(found, dict) else None
    if not isinstance(results, list):
        raise FloppyError("Floppy answered a search with something unexpected")
    exact = [
        r for r in results
        if isinstance(r, dict) and isinstance(r.get("title"), str)
        and isinstance(r.get("source"), str) and isinstance(r.get("media_id"), (str, int))
        and _plain(r["title"]) == _plain(title)
    ]  # fmt: skip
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
