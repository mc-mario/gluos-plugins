"""Three assistant tools on the owner's Google Calendar: ``add_event`` puts an event on it,
``upcoming`` lists the coming ones, ``find`` looks one up by words; ``calendar_events``, which
gives Notes the events of a range of days, past ones too (PLG.53); and, for the plugin's page,
``options`` (the account's calendars to choose from) and ``check`` (whether the account answers,
PST.12). No model calls.

Google's Calendar API v3 (``https://www.googleapis.com/calendar/v3``), with plain ``httpx``:

- Auth is the sign-in of the plugin's page (``ctx.access_token``, the manifest's ``oauth``), with the
  client of the owner's own Google Cloud project (README.md). Not connected, it is the refresh token
  an earlier setup asked the owner to paste, if they did: then
  ``POST https://oauth2.googleapis.com/token`` with ``grant_type=refresh_token`` answers an access
  token and ``expires_in``; it is kept in memory until a minute before it expires (the handler file
  runs afresh on every call, so the cache lives in ``sys.modules``) and sent as a Bearer token. A
  400 ``invalid_grant`` is a refresh token Google no longer honours (revoked, or a Cloud project
  in "Testing" for over a week): the owner connects. A 401 on a kept token gets one new token.
- ``POST /calendars/{id}/events`` inserts. The event id is made of the event's own details (Google
  takes 5 to 1024 characters of ``0-9a-v``), so the same capture tried again is a 409 and not a
  second event; the 409 is read, and an event the owner deleted meanwhile is restored.
- ``GET /calendars/{id}/events?singleEvents=true&orderBy=startTime&timeMin&timeMax&q`` lists;
  ``calendar_events`` follows ``nextPageToken`` for up to ``PAGES`` pages of ``PAGE`` events.
- ``GET /users/me/calendarList`` lists the account's calendars (scope
  ``calendar.calendarlist.readonly``; an access given before 0.3.0 lacks it and is a 403
  ``insufficientPermissions``: the owner connects again). The main one has ``primary: true`` and
  the account's address as its id.

Calendars: the setting ``calendars`` holds the ids chosen (up to 20); none is the main one, as
``calendar_id`` (before 0.3.0, moved into ``calendars`` by the manifest's ``config_moves``) was by
default. Every read asks each chosen calendar and merges what they answer by start, an event
shared by two once; a new event goes to the first. The main calendar is offered as ``primary``,
the value ``calendar_id`` saved, so what was saved keeps its name on the page.

Times: the assistant passes the owner's wall time (``2026-12-12T21:00``, or a date for an
all-day event); it becomes RFC 3339 with the offset of ``GLUEOS_TIMEZONE`` (``ctx.policy``). A time
the clocks skip or repeat, or one that carries its own offset, is refused in words the assistant
can act on, never guessed.

Only ``add_event`` changes anything, so only it asks ``ctx.gate`` for ``google_calendar_write``,
before any request; the scope ``calendar.events`` it was given lets it read events too. A failure
only the owner can fix raises a ``for_owner`` error, without a secret in its words.
"""

import base64
import hashlib
import json
import re
import sys
import time
import types
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

CLASS = "google_calendar_write"
READS = ("upcoming", "find")  # anything else changes the calendar, so it asks the gate first
API = "https://www.googleapis.com/calendar/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TIMEOUT_SECONDS = 10
PAGE, PAGES = 250, 10  # calendar_events reads at most 2,500 events of a range
DEFAULT_MINUTES = 60
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")  # fmt: skip
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
LOCAL = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(:\d{2})?")
# 403 reasons of an access given before 0.3.0, without the calendar list scope
SCOPE_SHORT = {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}
CACHE = "glueos_plugin_google_calendar_tokens"  # in sys.modules: handler.py runs afresh per call


class CalendarError(Exception):
    """Google could not be reached or refused the request; the message is in plain words for the
    owner (it never holds a secret)."""

    for_owner = True


class CalendarFault(CalendarError):
    """A :class:`CalendarError` whose ``fault`` says what the owner must do: ``connect`` (not
    connected), ``ended`` (Google ended the access), ``scope`` (connected before the calendar list
    was asked for), ``client_id`` or ``client_secret`` (Google named the client as the fault)."""

    def __init__(self, message, fault):
        super().__init__(message)
        self.fault = fault


class BadRequest(ValueError):
    """What the assistant passed cannot be used; the message says how to fix it."""


def handle(ctx, trigger, payload):
    if trigger["type"] == "check":
        return check(ctx)
    if trigger["type"] == "options":
        return options(ctx)
    if trigger["type"] == "calendar_events":
        return calendar_events(_google(ctx), payload, ctx.policy.timezone)
    tool = trigger["name"]
    if tool not in READS:
        verdict = ctx.gate(CLASS).verdict
        if verdict != "allow":
            why = "is turned off" if verdict == "deny" else "asks first"
            return {"done": f"Didn't add the event to Google Calendar: Google Calendar write {why}"
                            " in Autonomy", "added": False}  # fmt: skip
    google = _google(ctx)
    tz, now = ctx.policy.timezone, ctx.at.astimezone(ctx.policy.timezone)
    if tool == "add_event":
        return add_event(google, payload, tz, now)
    if tool == "upcoming":
        return upcoming(google, payload, tz, now)
    return find(google, payload, tz, now)


def _google(ctx):
    config = ctx.config
    chosen = [c for c in config.get("calendars") or [] if isinstance(c, str) and c.strip()]
    calendars = list(dict.fromkeys(c.strip() for c in chosen)) or ["primary"]
    if ctx.access_token() is not None:
        return _Google(lambda client, fresh: ctx.access_token(renew=fresh), calendars)
    if not config.get("refresh_token"):
        raise CalendarFault("Google Calendar isn't connected yet: press Connect on its page in"
                            " Settings, Plugins", "connect")  # fmt: skip
    pasted = _Pasted(config["client_id"], config["client_secret"], config["refresh_token"])
    return _Google(pasted.token, calendars)


def options(ctx):
    """The account's calendars, as the setting ``calendars`` offers them: the main one first, as
    ``primary``; one only its free and busy times can be read from is left out."""
    try:
        rows = _calendar_list(_google(ctx))
    except CalendarFault as error:
        if error.fault == "connect":
            said = "Connect your Google account first, then choose your calendars"
            raise CalendarError(said) from None
        raise
    found = [{"value": "primary" if row.get("primary") else row["id"], "label": _name(row)[:120]}
             | ({"detail": "primary"} if row.get("primary") else {}) for row in rows]  # fmt: skip
    found.sort(key=lambda option: option.get("detail") != "primary")
    return {"options": found[:200], "more": len(found) > 200}


def check(ctx):
    """One part, ``account``: whose account it is and how many calendars it reads, or what the
    owner must do. A problem under the client's settings only when Google named the client."""
    part = {"id": "account", "title": "Your account"}
    try:
        rows = _calendar_list(_google(ctx))
    except CalendarFault as error:
        said = {"connect": "Connect your Google account",
                "ended": "Google ended the access: connect your Google account again",
                "scope": "Connect your Google account again to let Gluos read your calendars",
                }.get(error.fault, "Google refused the client")  # fmt: skip
        problems = []
        if error.fault in ("client_id", "client_secret"):
            what = "client ID" if error.fault == "client_id" else "client secret"
            problems = [{"key": error.fault, "message": f"Google refused this {what}: copy it "
                         "again from Google Cloud, Credentials"}]  # fmt: skip
        return {"parts": [{**part, "ok": False, "says": said}], "problems": problems}
    except Exception as error:  # noqa: BLE001 - the core's words from ctx.access_token
        if getattr(type(error), "for_owner", False) is not True:
            raise
        return {"parts": [{**part, "ok": False, "says": _core_words(error)}],
                "problems": _core_problems(error)}  # fmt: skip
    primary = next((row for row in rows if row.get("primary")), None)
    account = str(primary["id"])[:100] if primary else None
    count = "one calendar" if len(rows) == 1 else f"{len(rows)} calendars"
    said = f"Connected as {account}, {count} to read" if account else f"Connected, {count} to read"
    return {"parts": [{**part, "ok": True, "says": said}], "problems": []}


def _core_words(error):
    """What the owner reads of an error the core raised giving the access token."""
    words = " ".join(str(error).split())
    if "Connect again" in words:
        return "Google ended the access: connect your Google account again"
    return words[:200] or "Google could not be reached"


def _core_problems(error):
    if "client ID" not in str(error):  # the core's words when Google refused the client
        return []
    return [{"key": "client_id", "message": "Google refused this client ID or its secret: copy "
             "both again from Google Cloud, Credentials"}]  # fmt: skip


def _calendar_list(google):
    """The calendars the account sees whose events can be read, in Google's order."""
    _, page = google.call("GET", "/users/me/calendarList", params={"maxResults": 250},
                          calendar=False)  # fmt: skip
    rows = page.get("items") if isinstance(page, dict) else None
    if not isinstance(rows, list):
        raise CalendarError("Google answered the list of calendars with something unexpected")
    return [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
            and row.get("accessRole") != "freeBusyReader" and not row.get("deleted")]  # fmt: skip


def _name(row):
    for key in ("summaryOverride", "summary"):
        if isinstance(row.get(key), str) and row[key].strip():
            return " ".join(row[key].split())
    return row["id"]


def calendar_events(google, payload, tz):
    """The events from ``from`` to ``to`` (days, inclusive, in ``tz``) as
    schemas/calendar-event.json says: the owner's wall time, a date for an all-day event."""
    first, last = _day(payload["from"], "from"), _day(payload["to"], "to") + timedelta(days=1)
    begin, until = (datetime(d.year, d.month, d.day, tzinfo=tz) for d in (first, last))
    asked = {"singleEvents": "true", "orderBy": "startTime", "maxResults": PAGE,
             "timeMin": begin.isoformat(), "timeMax": until.isoformat()}  # fmt: skip
    found = []
    for calendar in google.calendars:
        asked.pop("pageToken", None)
        for _ in range(PAGES):
            _, page = google.call("GET", "/events", params=asked, calendar=calendar)
            rows = page.get("items") if isinstance(page, dict) else None
            if not isinstance(rows, list):
                raise CalendarError("Google answered a list of events with something unexpected")
            found += [_event(row, tz) for row in rows
                      if isinstance(row, dict) and row.get("status") != "cancelled"]  # fmt: skip
            if not page.get("nextPageToken"):
                break
            asked["pageToken"] = page["nextPageToken"]
    return _merged(found, len(google.calendars))


def _merged(found, calendars, limit=None):
    """Events of several calendars as one list by start, an event two of them share once; one
    calendar's stay in Google's order."""
    if calendars > 1:
        found = sorted({e["id"]: e for e in reversed(found)}.values(), key=lambda e: e["start"])
    return found if limit is None else found[:limit]


def _event(row, tz):
    start, end = _read(row.get("start"), tz), _read(row.get("end"), tz)
    if start is None or end is None or not row.get("id"):
        raise CalendarError("Google answered an event with something unexpected")
    if not isinstance(start, datetime):  # all-day: Google's end is the day after the last one
        end = end - timedelta(days=1)
    title = (row.get("summary") or "").strip()[:1000] or "(no title)"
    event = {"id": row["id"], "title": title, "start": _iso(start), "end": _iso(end),
             "all_day": not isinstance(start, datetime)}  # fmt: skip
    if isinstance(row.get("location"), str) and row["location"].strip():
        event["location"] = row["location"].strip()[:1000]
    if isinstance(row.get("htmlLink"), str) and row["htmlLink"].startswith("https://"):
        event["url"] = row["htmlLink"][:2000]
    return event


def add_event(google, payload, tz, now):
    start, end = _span(payload, tz)
    body = {"summary": payload["summary"]}
    for key in ("location", "description"):
        if payload.get(key):
            body[key] = payload[key]
    body["start"], body["end"] = _stamp(start, tz), _stamp(end, tz, last=True)
    key = [body["summary"], body["start"], body["end"], body.get("location"),
           body.get("description")]  # fmt: skip
    body["id"] = base64.b32hexencode(hashlib.sha1(json.dumps(key).encode()).digest()).decode()
    body["id"] = body["id"].lower().rstrip("=")
    when = _said(start, end, now)
    status, event = google.call("POST", "/events", body=body, ok=(409,))
    if status == 409:  # the same event is already there, unless the owner deleted it since
        _, found = google.call("GET", f"/events/{body['id']}")
        if found.get("status") != "cancelled":
            return {"done": f"Event already in Google Calendar, {when}", "added": False,
                    "id": body["id"]}  # fmt: skip
        google.call("PATCH", f"/events/{body['id']}", body={**body, "status": "confirmed"})
    return {"done": f"Event added to Google Calendar, {when}", "added": True, "id": body["id"]}


def upcoming(google, payload, tz, now):
    days = payload.get("days", 7)
    found = _events(google, tz, now, now + timedelta(days=days), payload.get("limit", 20))
    if not found:
        said = "in the next day" if days == 1 else f"in the next {days} days"
        return {"done": f"Google Calendar holds no event {said}", "events": []}
    return {"done": f"Read the next {_count(found)} in Google Calendar", "events": found}


def find(google, payload, tz, now):
    first = payload.get("since")
    day = _day(first, "since") if first else now.date()
    begin = datetime(day.year, day.month, day.day, tzinfo=tz)
    found = _events(google, tz, now, begin + timedelta(days=payload.get("days", 90)),
                    payload.get("limit", 10), begin=begin, query=payload["query"])  # fmt: skip
    if not found:
        return {"done": f"Google Calendar holds no event matching {payload['query']}",
                "events": []}  # fmt: skip
    return {"done": f"Found {_count(found)} in Google Calendar", "events": found}


def _count(found):
    return "one event" if len(found) == 1 else f"{len(found)} events"


def _events(google, tz, now, until, limit, begin=None, query=None):
    asked = {"singleEvents": "true", "orderBy": "startTime", "maxResults": limit,
             "timeMin": (begin or now).isoformat(timespec="seconds"),
             "timeMax": until.isoformat(timespec="seconds")}  # fmt: skip
    if query:
        asked["q"] = query
    found = []
    for calendar in google.calendars:
        _, page = google.call("GET", "/events", params=asked, calendar=calendar)
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            raise CalendarError("Google answered a list of events with something unexpected")
        found += [_shown(row, tz, now) for row in rows
                  if isinstance(row, dict) and row.get("status") != "cancelled"]  # fmt: skip
    return _merged(found, len(google.calendars), limit)


def _shown(row, tz, now):
    """``{id, summary, when, start, end, all_day}`` and ``location`` when there is one; times
    are the owner's wall time, a date for an all-day event."""
    start, end = _read(row.get("start"), tz), _read(row.get("end"), tz)
    if start is None or end is None:
        raise CalendarError("Google answered an event with something unexpected")
    if not isinstance(start, datetime):  # all-day: Google's end is the day after the last one
        end = end - timedelta(days=1)
    shown = {"id": row.get("id"), "summary": row.get("summary") or "(no title)",
             "when": _said(start, end, now), "all_day": not isinstance(start, datetime),
             "start": _iso(start), "end": _iso(end), "location": row.get("location")}  # fmt: skip
    return {key: value for key, value in shown.items() if value is not None}


def _iso(moment):
    if isinstance(moment, datetime):
        return moment.replace(tzinfo=None).isoformat(timespec="minutes")
    return str(moment)


def _read(moment, tz):
    """Google's ``start`` or ``end`` as an aware local datetime, or a date; ``None`` if neither."""
    if not isinstance(moment, dict):
        return None
    try:
        if moment.get("dateTime"):
            return datetime.fromisoformat(moment["dateTime"]).astimezone(tz)
        return date.fromisoformat(moment["date"]) if moment.get("date") else None
    except (TypeError, ValueError):
        return None


def _span(payload, tz):
    """``(start, end)``: aware datetimes, or dates with ``end`` the last day for an all-day
    event."""
    start = _wall(payload["start"], tz, "start")
    if "end" in payload and "duration_minutes" in payload:
        raise BadRequest("Pass either end or duration_minutes, not both")
    if not isinstance(start, datetime):
        end = _wall(payload["end"], tz, "end") if "end" in payload else start
        if "duration_minutes" in payload:
            raise BadRequest("An all-day event has no duration_minutes: pass end as its last day")
        if isinstance(end, datetime):
            raise BadRequest("start is a date, so end must be a date too, or give start a time")
        if end < start:
            raise BadRequest("end is before start; end is the event's last day, inclusive")
        return start, end
    if "end" in payload:
        end = _wall(payload["end"], tz, "end")
        if not isinstance(end, datetime):
            raise BadRequest("start has a time, so end must too (YYYY-MM-DDTHH:MM)")
    else:
        minutes = timedelta(minutes=payload.get("duration_minutes", DEFAULT_MINUTES))
        end = (start.astimezone(UTC) + minutes).astimezone(
            tz
        )  # elapsed time, across a clock change
    if end.astimezone(UTC) <= start.astimezone(UTC):
        raise BadRequest("end must be after start")
    return start, end


def _day(value, name):
    if not DATE.fullmatch(value):
        raise BadRequest(f"{name} must be a date, YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise BadRequest(f"{name} {value} is not a real date") from None


def _wall(value, tz, name):
    """The owner's wall time ``value`` as an aware datetime in ``tz``, or a date."""
    value = value.strip()
    if DATE.fullmatch(value):
        return _day(value, name)
    found = LOCAL.fullmatch(value)
    if found is None:
        hint = " without Z or a UTC offset: the plugin adds the timezone" if re.search(
            r"(Z|[+-]\d{2}:?\d{2})$", value) else ""  # fmt: skip
        raise BadRequest(f"{name} must be the local time as YYYY-MM-DDTHH:MM{hint}, or a date "
                         f"YYYY-MM-DD for an all-day event; got {value!r}")  # fmt: skip
    try:
        naive = datetime.fromisoformat(f"{found[1]}T{found[2]}{found[3] or ''}")
    except ValueError:
        raise BadRequest(f"{name} {value!r} is not a real date and time") from None
    first, second = naive.replace(tzinfo=tz, fold=0), naive.replace(tzinfo=tz, fold=1)
    if first.utcoffset() == second.utcoffset():
        return first
    at = f"{found[2]} on {found[1]} in {tz.key}"
    if first.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != naive:
        raise BadRequest(f"{name}: {at} does not exist, the clocks go forward then; "
                         "pass a time before or after it")  # fmt: skip
    raise BadRequest(f"{name}: {at} happens twice, the clocks go back then; "
                     "pass a time before or after it")  # fmt: skip


def _stamp(moment, tz, last=False):
    """Google's ``start`` or ``end``: RFC 3339 with the offset for a time, a date for a day (an
    all-day ``end`` is exclusive: ``last`` says ``moment`` is the last day, so one more is sent)."""
    if isinstance(moment, datetime):
        return {"dateTime": moment.isoformat(timespec="seconds"), "timeZone": tz.key}
    return {"date": (moment + timedelta(days=1) if last else moment).isoformat()}


def _said(start, end, now):
    """``Friday 12 December, 21:00``; a day alone for an all-day event; the year too when it is
    not this one; ``... to Sunday 14 December`` for a run of days."""

    def one(moment):
        said = f"{WEEKDAYS[moment.weekday()]} {moment.day} {MONTHS[moment.month - 1]}"
        return said + (f" {moment.year}" if moment.year != now.year else "")

    if isinstance(start, datetime):
        return f"{one(start)}, {start:%H:%M}"
    return one(start) + (f" to {one(end)}" if end != start else "")


class _Pasted:
    """The access token of a refresh token the owner pasted."""

    def __init__(self, client_id, client_secret, refresh_token):
        self.secrets = (client_id, client_secret, refresh_token)
        digest = hashlib.sha256(json.dumps(self.secrets).encode()).hexdigest()
        holder = sys.modules.setdefault(CACHE, types.SimpleNamespace(tokens={}))
        self.tokens, self.key = holder.tokens, digest

    def token(self, client, fresh=False):
        kept = self.tokens.get(self.key)
        if kept and kept[1] > time.time() and not fresh:
            return kept[0]
        client_id, client_secret, refresh_token = self.secrets
        form = {"client_id": client_id, "client_secret": client_secret,
                "refresh_token": refresh_token, "grant_type": "refresh_token"}  # fmt: skip
        reply = _send(client, "POST", TOKEN_URL, data=form)
        answer = _json(reply)
        if reply.status_code != 200:
            self.tokens.pop(self.key, None)
            error = answer.get("error") if reply.status_code < 500 else None
            if error == "invalid_grant":
                raise CalendarFault("Google no longer honours the refresh token in this "
                                    "connector's settings (revoked or expired): press Connect "
                                    "on its page", "ended")  # fmt: skip
            if error in ("invalid_client", "unauthorized_client"):
                said = str(answer.get("error_description") or "").lower()
                raise CalendarFault("Google refused the client id or secret in this connector's "
                                    "settings", "client_id" if "not found" in said
                                    else "client_secret")  # fmt: skip
            raise CalendarError(f"Google answered {reply.status_code} when asked for access")
        token, lasts = answer.get("access_token"), answer.get("expires_in")
        if not isinstance(token, str) or not isinstance(lasts, int | float):
            raise CalendarError("Google answered a token with something unexpected")
        self.tokens[self.key] = (token, time.time() + lasts - 60)
        return token


class _Google:
    """The Calendar API of the chosen calendars (the first takes new events);
    ``token(client, fresh)`` gives the access token."""

    def __init__(self, token, calendars):
        self.token = token
        self.calendars = calendars

    def call(self, method, path, params=None, body=None, ok=(), calendar=None):
        """``(status, json)`` of one call about ``calendar`` (the first chosen when None; False:
        a path of the account, not of a calendar); a status in ``ok`` is returned, not raised."""
        if calendar is not False:
            path = f"/calendars/{_quote(calendar or self.calendars[0])}{path}"
        with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
            for fresh in (False, True):  # a token Google drops early gets one new one
                headers = {"Authorization": f"Bearer {self.token(client, fresh)}"}
                reply = _send(client, method, API + path, params=params, json=body,
                              headers=headers)  # fmt: skip
                if reply.status_code != 401:
                    break
        if reply.status_code in ok:
            return reply.status_code, {}
        if reply.status_code == 403 and SCOPE_SHORT & set(_reasons(reply)):
            raise CalendarFault("Google Calendar was connected before it read your calendars: "
                                "connect it again on its page", "scope")  # fmt: skip
        if reply.status_code >= 400:
            raise CalendarError(_refused(reply))
        return reply.status_code, _json(reply)


def _refused(reply):
    code = reply.status_code
    if code == 401:
        return "Google refused the access it was given: connect Google Calendar again on its page"
    reason = _reasons(reply)
    if code == 404:
        return "Google Calendar found no such calendar: choose your calendars again in its settings"
    if code == 403 and "accessNotConfigured" in reason:
        return "The Google Calendar API is not turned on in the owner's Google Cloud project"
    if code == 403 and ({"rateLimitExceeded", "userRateLimitExceeded"} & set(reason)):
        return "Google asked to wait: too many requests"
    if code == 403:
        return "Google refused: the account may not be allowed to write to this calendar"
    if code == 429:
        return "Google asked to wait: too many requests"
    return f"Google Calendar answered {code}"


def _reasons(reply):
    errors = (_json(reply).get("error") or {}) if reply.status_code < 500 else {}
    rows = errors.get("errors") if isinstance(errors, dict) else None
    found = [row.get("reason") for row in rows or [] if isinstance(row, dict)]
    details = errors.get("details") if isinstance(errors, dict) else None  # the newer shape
    return found + [row.get("reason") for row in details or [] if isinstance(row, dict)]


def _send(client, method, url, **kwargs):
    try:
        return client.request(method, url, **kwargs)
    except httpx.HTTPError:
        raise CalendarError("Google could not be reached") from None


def _json(reply):
    try:
        answer = reply.json()
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def _quote(text):
    return urllib.parse.quote(text, safe="")
