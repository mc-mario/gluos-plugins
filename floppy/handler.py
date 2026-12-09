"""One assistant tool: mark a film, a series or a game as completed in the owner's Floppy. No model
calls.

Floppy (a Yamtrack fork) documents its API at ``<base_url>/api/openapi.yaml``. Two calls:
``GET /api/v1/search/<media_type>/?search=`` (scope ``catalog:read``) finds the title, and
``POST /api/v1/media/<media_type>/`` (``watchlist:write``) adds one consumption with ``status`` 3
(Completed), ``score`` on its 0-10 scale and ``end_date``. Only a title that matches exactly one
result (after the year, when given) is recorded: anything else is said in ``done``, never guessed.
The ``Idempotency-Key`` is the body's hash, so a capture tried again within Floppy's 24 hours does
not log the same play twice. Nothing is asked of Floppy unless ``ctx.gate`` allows
``floppy_record``; a failure only the owner can fix (address, token, Floppy down) raises, without
the token in its words.
"""

import hashlib
import json
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

CLASS = "floppy_record"
MEDIA = {"film": "movie", "series": "tv", "game": "game"}
COMPLETED = 3
TIMEOUT_SECONDS = 10
MAX_BYTES = 2_000_000


class FloppyError(Exception):
    """Floppy could not be reached or refused the request; the message is in plain words."""


def handle(ctx, trigger, payload):
    title = payload["title"]
    verdict = ctx.gate(CLASS).verdict
    if verdict != "allow":
        why = "is turned off" if verdict == "deny" else "asks first"
        return {"done": f"Didn't record {title} in Floppy: Floppy record {why} in Autonomy",
                "recorded": False}  # fmt: skip
    base, token = ctx.config["base_url"].rstrip("/"), ctx.config["token"]
    media_type = MEDIA[payload["kind"]]
    query = urllib.parse.urlencode({"search": title, "limit": 20})
    found = _call(base, token, "GET", f"/api/v1/search/{media_type}/?{query}")
    matches = _matches(found, title, payload.get("year"))
    if len(matches) != 1:
        return {"done": _unmatched(title, matches), "recorded": False}
    (match,) = matches
    body = {"source": match["source"], "media_id": match["media_id"], "status": COMPLETED}
    if "rating" in payload:
        body["score"] = payload["rating"]
    if "date" in payload:
        body["end_date"] = payload["date"]
    _call(base, token, "POST", f"/api/v1/media/{media_type}/", body)
    return {"done": f"Marked {_named(match)} as {_finished(payload['kind'])} in Floppy",
            "recorded": True}  # fmt: skip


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


def _unmatched(title, matches):
    if not matches:
        return f"Didn't record {title} in Floppy: no title there matches it"
    named = ", ".join(_named(m) for m in matches[:3])
    return f"Didn't record {title} in Floppy: several titles match ({named}); a year would tell"


def _named(result):
    year = result.get("year")
    return f"{result['title']} ({year})" if isinstance(year, int) else result["title"]


def _finished(kind):
    return "played" if kind == "game" else "watched"


def _plain(text):
    folded = unicodedata.normalize("NFKD", text).casefold()
    kept = "".join(c for c in folded if c.isalnum() or c.isspace())
    return " ".join(kept.split())


def _call(base, token, method, path, body=None):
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
