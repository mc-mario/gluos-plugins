"""PLG.44: plugins/google-calendar gives the assistant ``google-calendar__add_event``, which puts an
event on the owner's Google Calendar, and two tools that only read it: ``__upcoming`` and
``__find``. A capture that names a day and a time ends with an *Event added to Google Calendar*
line on the note.

The repo's real plugin, database, runtime and tool surface; the capture run uses the fake harness
of ``test_capture_run`` (the model). Only the HTTP edge is faked (``httpx.HTTPTransport``): the
OAuth token endpoint and Calendar API v3 as Google documents them (an ``events`` resource, 409 for
an id already used, ``{"error": "invalid_grant"}`` for a refresh token no longer honoured). Times
run on a clock the tests set, in Europe/Madrid; names and places are made up.
"""

import base64
import json
import re
import sqlite3
import sys
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos import db
from glueos.domain import autonomy, capture, cmd
from glueos.mcp_tools import Scope, list_tools, stdio
from glueos.plugins import oauth, registry, runtime
from glueos.policy import Policy
from tests.test_capture_run import FakeHarness, ingest, lines_of, texts

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, CLASS = "google-calendar", "google_calendar_write"
ADD, UPCOMING, FIND = (
    "google_calendar__add_event",
    "google_calendar__upcoming",
    "google_calendar__find",
)
SECRETS = {"client_id": "1234-abc.apps.googleusercontent.com",
           "client_secret": "GOCSPX-client-secret",
           "refresh_token": "1//0g-refresh-token-xyz"}  # fmt: skip
MADRID = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)  # a Thursday
Setter = Callable[[autonomy.Tier], None]


class Google:
    """Answers like Google's token endpoint and Calendar API from ``held`` (events by id).
    ``refresh_token`` is the one it honours; ``live`` the access token it accepts."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, Any]] = {}
        self.refresh_token = SECRETS["refresh_token"]
        self.live: str | None = None
        self.issued = 0
        self.down = False
        self.forbid: str | None = None  # a 403 reason for every API call
        self.calls: list[httpx.Request] = []
        self.calendars: list[dict[str, Any]] = [
            {"kind": "calendar#calendarListEntry", "id": "ana@example.com", "summary": "Ana",
             "accessRole": "owner", "primary": True},
        ]  # fmt: skip
        self.scoped = True  # the access was given the calendarlist scope (PST.12)

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        url = urlsplit(str(request.url))
        if url.netloc == "oauth2.googleapis.com":
            return self.token(request)
        assert url.netloc == "www.googleapis.com", url
        if request.headers.get("Authorization") != f"Bearer {self.live}":
            return self.error(401, "Invalid Credentials", "authError")
        if self.forbid:
            return self.error(403, "Forbidden", self.forbid)
        if url.path == "/calendar/v3/users/me/calendarList":
            if not self.scoped:
                return self.error(403, "Request had insufficient authentication scopes.",
                                  "insufficientPermissions")  # fmt: skip
            return httpx.Response(200, json={"kind": "calendar#calendarList",
                                             "items": self.calendars})  # fmt: skip
        path, query = unquote(url.path).removeprefix("/calendar/v3/calendars/"), parse_qs(url.query)
        calendar, _, rest = path.partition("/events")
        query["calendar"] = [calendar]
        assert calendar != "", path
        method = request.method
        sent = json.loads(request.content) if request.content else None
        if method == "POST":
            assert sent is not None
            if sent["id"] in self.held:
                return self.error(409, "The requested identifier already exists.", "duplicate")
            self.held[sent["id"]] = {**sent, "status": "confirmed", "kind": "calendar#event"}
            return httpx.Response(200, json=self.held[sent["id"]])
        if rest:
            found = self.held.get(rest.removeprefix("/"))
            if found is None:
                return self.error(404, "Not Found", "notFound")
            if method == "PATCH":
                found.update(sent or {})
            return httpx.Response(200, json=found)
        return httpx.Response(200, json=self.listing(query))

    def token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        secret = form.get("client_secret")
        if (basic := request.headers.get("Authorization", "")).startswith("Basic "):
            secret = base64.b64decode(basic.removeprefix("Basic ")).decode().split(":")[1]
        if form.get("client_id", SECRETS["client_id"]) != SECRETS["client_id"]:
            said = "The OAuth client was not found."
            return httpx.Response(401, json={"error": "invalid_client", "error_description": said})
        if secret != SECRETS["client_secret"]:
            return httpx.Response(401, json={"error": "invalid_client",
                                             "error_description": "Unauthorized"})  # fmt: skip
        given = {}
        if form["grant_type"] == "authorization_code":  # access_type=offline: a refresh token too
            given = {"refresh_token": self.refresh_token}
        elif form["refresh_token"] != self.refresh_token:
            return httpx.Response(400, json={"error": "invalid_grant",
                                             "error_description": "Revoked."})  # fmt: skip
        self.issued += 1
        self.live = f"ya29.access-{self.issued}"
        return httpx.Response(200, json={"access_token": self.live, "expires_in": 3599, **given,
                                         "scope": "https://www.googleapis.com/auth/calendar.events",
                                         "token_type": "Bearer"})  # fmt: skip

    def listing(self, query: dict[str, list[str]]) -> dict[str, Any]:
        assert query["singleEvents"] == ["true"] and query["orderBy"] == ["startTime"]
        low, high = (
            datetime.fromisoformat(query["timeMin"][0]),
            datetime.fromisoformat(query["timeMax"][0]),
        )
        words = query["q"][0].casefold() if "q" in query else None

        def begins(event: dict[str, Any]) -> datetime:
            start = event["start"]
            if "dateTime" in start:
                return datetime.fromisoformat(start["dateTime"])
            return datetime.fromisoformat(start["date"]).replace(tzinfo=UTC)

        rows = sorted((e for e in self.held.values() if low <= begins(e) < high
                       and e.get("calendar", query["calendar"][0]) == query["calendar"][0]),
                      key=begins)  # an event without "calendar" is in every one  # fmt: skip
        if words:
            rows = [e for e in rows if words in json.dumps(e).casefold()]
        rows = rows[: int(query["maxResults"][0])]
        return {"kind": "calendar#events", "items": [e for e in rows if e["status"] != "cancelled"]
                + [e for e in rows if e["status"] == "cancelled"]}  # fmt: skip

    @staticmethod
    def error(status: int, message: str, reason: str) -> httpx.Response:
        error = {"code": status, "message": message, "errors": [{"reason": reason}]}
        return httpx.Response(status, json={"error": error})

    def asked(self) -> list[str]:
        return [
            f"{c.method} {unquote(c.url.path).removeprefix('/calendar/v3/calendars')}"
            for c in self.calls
        ]

    def api(self) -> list[httpx.Request]:
        return [c for c in self.calls if c.url.host == "www.googleapis.com"]

    def tokens(self) -> int:
        return len([c for c in self.calls if c.url.host == "oauth2.googleapis.com"])


def event(n: int, summary: str, start: str, end: str, **more: Any) -> dict[str, Any]:
    """An ``Event`` as Google answers it; ``start``/``end``: a dateTime with offset, or a date."""

    def when(value: str) -> dict[str, str]:
        return {"dateTime": value} if "T" in value else {"date": value}

    return {"kind": "calendar#event", "id": f"e{n}", "status": "confirmed", "summary": summary,
            "start": when(start), "end": when(end), **more}  # fmt: skip


@pytest.fixture(autouse=True)
def fresh_tokens() -> None:
    sys.modules.pop("glueos_plugin_google_calendar_tokens", None)  # the in-memory access tokens


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    fake = Google()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, r: fake.respond(r))
    monkeypatch.setenv("GLUEOS_TIMEZONE", "Europe/Madrid")
    return fake


@pytest.fixture
def tier(conn: sqlite3.Connection, google: Google, monkeypatch: pytest.MonkeyPatch) -> Setter:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, dict(SECRETS))

    def set_tier(value: autonomy.Tier) -> None:
        autonomy.set_tier(conn, CLASS, value, Policy())

    set_tier("auto")
    return set_tier


def run(conn: sqlite3.Connection, tool: str, at: datetime = NOW, **args: Any) -> Any:
    """The handler's own answer (or its exception), at the clock ``at``, in Europe/Madrid."""
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    (trigger,) = [t for t in manifest["triggers"] if t.get("name") == tool]
    result, _ = runtime.run_plugin(conn, ID, trigger, args, plugins_dir=PLUGINS,
                                   policy=Policy(timezone=MADRID), at=at)  # fmt: skip
    return result


def call(conn: sqlite3.Connection, tool: str, **args: Any) -> tuple[bool, Any]:
    """Through the tool surface the assistant uses: the schema, then the handler."""
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return answer["result"]["isError"], (text if answer["result"]["isError"] else json.loads(text))


def test_adds_an_event_in_the_owners_timezone_with_the_footer_line(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    said = run(conn, "add_event", summary="Cena con Ana", start="2026-12-11T21:00",
               location="Casa Lucio", description="Con Ana, sin postre")  # fmt: skip
    assert said["done"] == "Event added to Google Calendar, Friday 11 December, 21:00"
    assert said["added"] is True and re.fullmatch(r"[0-9a-v]{32}", said["id"])
    assert google.asked() == ["POST /token", "POST /primary/events"]
    token, insert = google.calls
    assert parse_qs(token.content.decode()) == {
        "client_id": [SECRETS["client_id"]], "client_secret": [SECRETS["client_secret"]],
        "refresh_token": [SECRETS["refresh_token"]], "grant_type": ["refresh_token"],
    }  # fmt: skip
    assert str(token.url) == "https://oauth2.googleapis.com/token"
    assert str(insert.url) == "https://www.googleapis.com/calendar/v3/calendars/primary/events"
    assert insert.headers["Authorization"] == "Bearer ya29.access-1"
    assert json.loads(insert.content) == {
        "summary": "Cena con Ana",
        "location": "Casa Lucio",
        "description": "Con Ana, sin postre",
        "start": {"dateTime": "2026-12-11T21:00:00+01:00", "timeZone": "Europe/Madrid"},
        "end": {"dateTime": "2026-12-11T22:00:00+01:00", "timeZone": "Europe/Madrid"},
        "id": said["id"],
    }  # one hour by default; no attendees, ever
    assert date(2026, 12, 11).strftime("%A") == "Friday"


def test_end_and_duration_are_kept_and_the_summer_offset_is_used(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    run(conn, "add_event", summary="Dentist", start="2026-07-15T20:00", duration_minutes=45)
    run(conn, "add_event", summary="Workshop", start="2026-07-16T09:30:00", end="2026-07-16T13:00")
    first, second = (json.loads(c.content) for c in google.api())
    assert (first["start"]["dateTime"], first["end"]["dateTime"]) == (
        "2026-07-15T20:00:00+02:00", "2026-07-15T20:45:00+02:00")  # fmt: skip
    assert (second["start"]["dateTime"], second["end"]["dateTime"]) == (
        "2026-07-16T09:30:00+02:00", "2026-07-16T13:00:00+02:00")  # fmt: skip


def test_an_event_across_the_clocks_going_forward_lasts_the_time_asked(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    said = run(conn, "add_event", summary="Night shift", start="2026-03-29T01:30")
    sent = json.loads(google.api()[0].content)
    assert sent["start"]["dateTime"] == "2026-03-29T01:30:00+01:00"
    assert sent["end"]["dateTime"] == "2026-03-29T03:30:00+02:00"  # one real hour later
    assert said["done"] == "Event added to Google Calendar, Sunday 29 March, 01:30"


@pytest.mark.parametrize(
    ("start", "words"),
    [
        ("2026-03-29T02:30", "does not exist, the clocks go forward"),
        ("2026-10-25T02:30", "happens twice, the clocks go back"),
        ("2026-12-11T21:00Z", "without Z or a UTC offset"),
        ("2026-12-11T21:00+01:00", "without Z or a UTC offset"),
        ("el viernes a las 21:00", "must be the local time as YYYY-MM-DDTHH:MM"),
        ("2026-12-11T25:00", "is not a real date and time"),
        ("2026-02-30", "is not a real date"),
    ],
)
def test_a_time_that_cannot_be_read_is_an_error_the_assistant_can_act_on(
    conn: sqlite3.Connection, tier: Setter, google: Google, start: str, words: str
) -> None:
    error, text = call(conn, ADD, summary="Cena", start=start)
    assert error and words in text
    assert google.calls == []  # nothing was asked of Google


@pytest.mark.parametrize(
    ("args", "words"),
    [
        ({"start": "2026-12-11T21:00", "end": "2026-12-11T20:00"}, "end must be after start"),
        ({"start": "2026-12-11T21:00", "end": "2026-12-11"}, "end must too"),
        (
            {"start": "2026-12-11T21:00", "end": "2026-12-11T22:00", "duration_minutes": 30},
            "not both",
        ),
        ({"start": "2026-12-11", "end": "2026-12-11T22:00"}, "end must be a date too"),
        ({"start": "2026-12-11", "end": "2026-12-10"}, "end is before start"),
        ({"start": "2026-12-11", "duration_minutes": 30}, "has no duration_minutes"),
    ],
)
def test_an_end_that_does_not_fit_the_start_is_refused(
    conn: sqlite3.Connection, tier: Setter, google: Google, args: dict[str, Any], words: str
) -> None:
    error, text = call(conn, ADD, summary="Cena", **args)
    assert error and words in text
    assert google.calls == []


def test_an_all_day_event_sends_dates_with_an_exclusive_end(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    day = run(conn, "add_event", summary="Cumple de Ana", start="2026-12-24")
    trip = run(conn, "add_event", summary="Viaje", start="2026-12-24", end="2026-12-26")
    later = run(conn, "add_event", summary="Reyes", start="2027-01-06")
    assert day["done"] == "Event added to Google Calendar, Thursday 24 December"
    assert (
        trip["done"]
        == "Event added to Google Calendar, Thursday 24 December to Saturday 26 December"
    )
    assert later["done"] == "Event added to Google Calendar, Wednesday 6 January 2027"
    one, many, _ = (json.loads(c.content) for c in google.api())
    assert (one["start"], one["end"]) == ({"date": "2026-12-24"}, {"date": "2026-12-25"})
    assert (many["start"], many["end"]) == ({"date": "2026-12-24"}, {"date": "2026-12-27"})


def test_the_same_event_tried_again_is_not_added_twice_unless_it_was_deleted(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    args: dict[str, Any] = {"summary": "Cena con Ana", "start": "2026-12-11T21:00"}
    first = run(conn, "add_event", **args)
    again = run(conn, "add_event", **args)
    assert again == {"done": "Event already in Google Calendar, Friday 11 December, 21:00",
                     "added": False, "id": first["id"]}  # fmt: skip
    assert len(google.held) == 1
    assert google.asked() == ["POST /token", "POST /primary/events", "POST /primary/events",
                              f"GET /primary/events/{first['id']}"]  # fmt: skip
    other = run(conn, "add_event", summary="Cena con Ana", start="2026-12-11T21:30")
    assert other["id"] != first["id"] and len(google.held) == 2
    google.held[first["id"]]["status"] = "cancelled"  # the owner deleted it since
    back = run(conn, "add_event", **args)
    assert back["added"] is True and back["id"] == first["id"]
    assert google.asked()[-1] == f"PATCH /primary/events/{first['id']}"
    assert google.held[first["id"]]["status"] == "confirmed"


def test_upcoming_and_find_list_the_calendar_in_the_owners_time(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    google.held = {e["id"]: e for e in [
        event(1, "Cena con Ana", "2026-12-11T21:00:00+01:00", "2026-12-11T22:00:00+01:00",
              location="Casa Lucio"),
        event(2, "Vuelo a Lisboa", "2026-12-12T06:15:00Z", "2026-12-12T08:00:00Z"),
        event(3, "Cumple de Ana", "2026-12-13", "2026-12-14"),
        event(4, "Viaje", "2026-12-14", "2026-12-17"),
        event(5, "Cita cancelada", "2026-12-12", "2026-12-13"),
        event(6, "Comida de equipo", "2027-01-20T14:00:00+01:00", "2027-01-20T15:00:00+01:00"),
    ]}  # fmt: skip
    google.held["e5"]["status"] = "cancelled"
    said = run(conn, "upcoming", days=7)
    assert said["done"] == "Read the next 4 events in Google Calendar"
    assert said["events"] == [
        {"id": "e1", "summary": "Cena con Ana", "when": "Friday 11 December, 21:00",
         "all_day": False, "start": "2026-12-11T21:00", "end": "2026-12-11T22:00",
         "location": "Casa Lucio"},
        {"id": "e2", "summary": "Vuelo a Lisboa", "when": "Saturday 12 December, 07:15",
         "all_day": False, "start": "2026-12-12T07:15", "end": "2026-12-12T09:00"},
        {"id": "e3", "summary": "Cumple de Ana", "when": "Sunday 13 December", "all_day": True,
         "start": "2026-12-13", "end": "2026-12-13"},
        {"id": "e4", "summary": "Viaje", "when": "Monday 14 December to Wednesday 16 December",
         "all_day": True, "start": "2026-12-14", "end": "2026-12-16"},
    ]  # fmt: skip
    asked = parse_qs(urlsplit(str(google.api()[-1].url)).query)
    assert asked["timeMin"] == ["2026-12-10T10:00:00+01:00"]  # now, 09:00 UTC, in Madrid
    assert asked["timeMax"] == ["2026-12-17T10:00:00+01:00"] and asked["maxResults"] == ["20"]
    assert google.asked()[0] == "POST /token" and google.tokens() == 1

    ana = run(conn, "find", query="ana")
    assert ana["done"] == "Found 2 events in Google Calendar"
    assert [e["id"] for e in ana["events"]] == ["e1", "e3"]
    window = parse_qs(urlsplit(str(google.api()[-1].url)).query)
    assert window["q"] == ["ana"] and window["maxResults"] == ["10"]
    assert window["timeMin"] == ["2026-12-10T00:00:00+01:00"]  # today's midnight, local
    assert window["timeMax"] == ["2027-03-10T00:00:00+01:00"]  # 90 days on
    assert [e["id"] for e in run(conn, "find", query="equipo", days=366)["events"]] == ["e6"]
    assert run(conn, "find", query="equipo", since="2026-12-20", days=10)["events"] == []
    assert run(conn, "find", query="nada") == {
        "done": "Google Calendar holds no event matching nada", "events": []}  # fmt: skip
    assert run(conn, "upcoming", days=2)["events"][0]["id"] == "e1"
    google.held = {}
    assert run(conn, "upcoming", days=1) == {
        "done": "Google Calendar holds no event in the next day", "events": []}  # fmt: skip
    assert all(c.method in ("GET", "POST") and c.url.path.endswith("/token") == (c.method == "POST")
               for c in google.calls)  # the only POSTs are token requests  # fmt: skip


@pytest.mark.parametrize(
    ("value", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
def test_adds_nothing_unless_the_gate_allows_but_reads_still_work(
    conn: sqlite3.Connection, tier: Setter, google: Google, value: autonomy.Tier, why: str
) -> None:
    tier(value)
    assert run(conn, "add_event", summary="Cena", start="2026-12-11T21:00") == {
        "done": f"Didn't add the event to Google Calendar: Google Calendar write {why} in Autonomy",
        "added": False,
    }  # fmt: skip
    assert google.calls == []
    google.held["e1"] = event(1, "Cena", "2026-12-11T21:00:00+01:00", "2026-12-11T22:00:00+01:00")
    assert run(conn, "upcoming")["events"][0]["id"] == "e1"
    assert run(conn, "find", query="cena")["events"][0]["id"] == "e1"


def test_the_access_token_is_kept_until_it_expires_and_renewed_when_google_drops_it(
    conn: sqlite3.Connection, tier: Setter, google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    run(conn, "upcoming")
    run(conn, "upcoming")
    assert google.tokens() == 1 and {c.headers["Authorization"] for c in google.api()} == {
        "Bearer ya29.access-1"}  # fmt: skip
    clock[0] += 3600  # past expires_in (3599) less a minute
    run(conn, "upcoming")
    assert (
        google.tokens() == 2 and google.api()[-1].headers["Authorization"] == "Bearer ya29.access-2"
    )
    google.live = "dropped-by-google"  # revoked early: one 401, one new token, the call goes on
    assert run(conn, "upcoming")["events"] == []
    assert google.tokens() == 3 and google.asked()[-3:] == [
        "GET /primary/events", "POST /token", "GET /primary/events"]  # fmt: skip
    google.live = None
    registry.enable(conn, ID, {**SECRETS, "refresh_token": "1//0g-another"})
    google.refresh_token = "1//0g-another"  # another token is another login: no cache shared
    run(conn, "upcoming")
    assert google.tokens() == 4


def test_a_refresh_token_google_no_longer_honours_asks_the_owner_to_reconnect(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    google.refresh_token = "1//0g-new-one"
    asked: list[tuple[str, dict[str, Any]]] = [
        ("add_event", {"summary": "Cena", "start": "2026-12-11T21:00"}),
        ("upcoming", {}),
    ]
    for tool, args in asked:  # fmt: skip
        with pytest.raises(Exception, match="no longer honours the refresh token") as caught:
            run(conn, tool, **args)
        assert getattr(caught.value, "for_owner", False) is True
    health = conn.execute(
        "SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)
    ).fetchone()
    assert health[0].startswith(runtime.FOR_OWNER) and "press Connect" in health[0]
    assert not any(secret in health[0] for secret in SECRETS.values())
    error, text = call(conn, UPCOMING)
    assert error and "press Connect" in text and SECRETS["refresh_token"] not in text
    assert google.api() == []  # no calendar call without an access token


async def test_it_connects_by_signing_in_in_place_of_a_pasted_token(
    google: Google, make_client: Any, conn: sqlite3.Connection
) -> None:
    """PLX.11: Connect on its page; no refresh token is asked for, and one pasted is not used."""
    client_only = {k: v for k, v in SECRETS.items() if k != "refresh_token"}
    base = f"/api/v1/plugins/{ID}"
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as c:
        on = await c.post(f"{base}/enable", json={"config": client_only})
        assert on.status_code == 200 and on.json()["check"]["parts"][0]["says"] == (
            "Connect your Google account"
        )  # PST.12: the check runs on Save
        with pytest.raises(Exception, match="press Connect on its page"):
            run(conn, "upcoming")
        url = (await c.post(f"{base}/oauth/connect")).json()["url"]
        asked = parse_qs(urlsplit(url).query)
        assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert asked["scope"] == [
            "https://www.googleapis.com/auth/calendar.events"
            " https://www.googleapis.com/auth/calendar.calendarlist.readonly"
        ]
        assert asked["access_type"] == ["offline"] and asked["prompt"] == ["consent"]
        google.refresh_token = "1//0g-from-signing-in"
        back = {"code": "4/0A-code", "state": asked["state"][0]}
        reply = await c.get(f"{base}/oauth/callback", params=back)
        assert reply.headers["location"].startswith("/?connected=1#")

        assert run(conn, "upcoming")["events"] == [] and google.tokens() == 1
        await c.post(f"{base}/enable", json={"config": SECRETS})  # an old pasted one too
        google.live = "dropped-by-google"  # refused early: one new token, the call goes on
        assert run(conn, "upcoming")["events"] == [] and google.tokens() == 2
        assert google.api()[-1].headers["Authorization"] == f"Bearer {google.live}"
        google.refresh_token, google.live = "ended", None
        with pytest.raises(Exception, match="no longer has access to your account. Connect again"):
            run(conn, "upcoming")
        said = (await c.post(f"{base}/check")).json()
        assert said["ok"] is False and said["problems"] == []
        ended = "Google ended the access: connect your Google account again"
        assert said["parts"][0]["says"] == ended
        assert (await c.delete(f"{base}/oauth")).status_code == 204
        google.refresh_token = SECRETS["refresh_token"]
        assert run(conn, "upcoming")["events"] == []  # the pasted one is still read


@pytest.mark.parametrize(
    ("setup", "words"),
    [
        (lambda g: setattr(g, "down", True), "Google could not be reached"),
        (lambda g: setattr(g, "forbid", "accessNotConfigured"), "Calendar API is not turned on"),
        (lambda g: setattr(g, "forbid", "forbidden"), "may not be allowed to write"),
        (lambda g: setattr(g, "forbid", "rateLimitExceeded"), "asked to wait"),
    ],
)
def test_failures_are_plain_words_that_never_show_a_secret(
    conn: sqlite3.Connection,
    tier: Setter,
    google: Google,
    setup: Callable[[Google], None],
    words: str,  # fmt: skip
) -> None:
    setup(google)
    error, text = call(conn, FIND, query="cena")
    assert error and words in text
    assert not any(secret in text for secret in SECRETS.values())


def test_a_wrong_client_secret_and_a_missing_calendar_are_said_plainly(
    conn: sqlite3.Connection, tier: Setter, google: Google
) -> None:
    registry.enable(conn, ID, {**SECRETS, "client_secret": "GOCSPX-wrong"})
    error, text = call(conn, UPCOMING)
    assert error and "refused the client id or secret" in text and "GOCSPX-wrong" not in text
    registry.enable(conn, ID, {**SECRETS, "calendars": ["team@group.calendar.google.com"]})
    google.held = {}
    run(conn, "upcoming")
    assert google.asked()[-1] == "GET /team@group.calendar.google.com/events"
    assert str(google.api()[-1].url).split("?")[0].endswith(
        "/calendars/team%40group.calendar.google.com/events")  # fmt: skip


def test_the_secrets_are_secret_settings_and_no_calendar_chosen_is_the_main_one() -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    props = manifest["config_schema"]["properties"]
    assert [k for k, v in props.items() if v.get("writeOnly")] == [
        "client_id", "client_secret", "refresh_token"]  # fmt: skip
    assert props["calendars"]["default"] == []
    assert manifest["config_schema"]["required"] == ["client_id", "client_secret"]
    tools = {t["name"]: t for t in manifest["triggers"] if t["type"] == "tool"}
    assert all(tools[name]["read_only"] for name in ("upcoming", "find"))
    assert "read_only" not in tools["add_event"]
    assert manifest["capabilities"] == ["external:google_calendar_write"]
    assert oauth.callback_path(ID) in (PLUGINS / ID / "README.md").read_text()


async def test_the_plugin_list_names_its_tools(client: httpx.AsyncClient, tier: Setter) -> None:
    """WEB.211: a note's '@' offers Add to calendar when a plugin that is on lists add_event."""
    (view,) = [p for p in (await client.get("/api/v1/plugins")).json() if p["id"] == ID]
    assert view["enabled"] is True and "add_event" in view["tools"]


async def test_a_capture_with_a_day_and_a_time_ends_with_an_event_added_line(
    client: httpx.AsyncClient,
    tier: Setter,
    google: Google,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = FakeHarness(db_path)

    def port(scope: Scope) -> FakeHarness:
        harness.scopes.append(scope)
        return harness

    monkeypatch.setattr(capture, "harness_port", port)

    def rows(sql: str, *args: Any) -> list[sqlite3.Row]:
        return _rows(db_path, sql, *args)

    today = datetime.now(MADRID)
    friday = (today + timedelta(days=(4 - today.weekday()) % 7 or 7)).date()
    year = f" {friday.year}" if friday.year != today.year else ""
    harness.plan = [(ADD, {"summary": "Cena con Ana", "start": f"{friday}T21:00"})]
    note = await ingest(client, "Cena con Ana el viernes a las 21:00")

    assert ADD in harness.calls[0]["allowed_tools"]
    (row,) = lines_of(rows, note["id"])
    said = f"Event added to Google Calendar, Friday {friday.day} {friday:%B}{year}, 21:00"
    assert texts(row) == [(said, True)]
    sent = json.loads(google.api()[0].content)
    assert sent["summary"] == "Cena con Ana" and sent["start"]["dateTime"].startswith(
        f"{friday}T21:00"
    )
    # reading the calendar alone is no action on the note: it leaves no line
    harness.plan = [(UPCOMING, {})]
    other = await ingest(client, "what do I have this week?")
    assert lines_of(rows, other["id"]) == []


def _rows(db_path: Path, sql: str, *args: Any) -> list[sqlite3.Row]:
    conn = db.connect(db_path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()
