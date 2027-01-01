"""PLG.53: a plugin's ``calendar_events`` trigger puts its calendar's events on Notes' days, through
``GET /api/v1/calendar/events``, each with the notes made from it (``props.event``).

Plugins written to a temporary folder stand for calendars that answer, fail, are slow or answer
nonsense; the repo's google-calendar plugin answers with Google's HTTP edge faked as
``test_google_calendar_plugin`` fakes it. The app, database and runtime are real.
"""

import json
import sqlite3
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos.domain import calendar
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from glueos.validation import validate_calendar_event
from tests.test_google_calendar_plugin import MADRID, PLUGINS, SECRETS, Google, event
from tests.test_plugins import MakeClient

ANSWERS = """
import os
from pathlib import Path

def handle(ctx, trigger, payload):
    with Path(os.environ["CALENDAR_CALLS"]).open("a") as calls:
        calls.write(f"{payload['from']} {payload['to']}\\n")
    return [
        {"id": "dentist", "title": "Dentist", "start": "2026-12-22T09:30",
         "end": "2026-12-22T10:00", "all_day": False, "location": "Calle Mayor 4"},
        {"id": "lunch", "title": "Lunch with Laura", "start": "2026-12-22T13:30",
         "end": "2026-12-22T15:00", "all_day": False},
        {"id": "trip", "title": "Holidays", "start": "2026-12-21", "end": "2026-12-23",
         "all_day": True},
        {"id": "far", "title": "Next year", "start": "2027-03-01T10:00",
         "end": "2027-03-01T11:00", "all_day": False},
    ]
"""
FAILS = """
class Down(Exception):
    for_owner = True

def handle(ctx, trigger, payload):
    raise Down("Work calendar could not be reached")
"""
SLOW = "import time\n\ndef handle(ctx, trigger, payload):\n    time.sleep(1.5)\n    return []\n"
NONSENSE = "def handle(ctx, trigger, payload):\n    return {'events': []}\n"


def write(root: Path, plugin_id: str, name: str, handler: str) -> None:
    folder = root / plugin_id
    folder.mkdir(parents=True)
    manifest = {"id": plugin_id, "name": name, "version": "1.0.0", "mode": "deterministic",
                "triggers": [{"type": "calendar_events"}], "capabilities": [],
                "entry": {"handler": "handler.py"}}  # fmt: skip
    (folder / "plugin.json").write_text(json.dumps(manifest))
    (folder / "handler.py").write_text(handler)


@pytest.fixture(autouse=True)
def fresh_cache() -> None:
    calendar.forget()
    sys.modules.pop("glueos_plugin_google_calendar_tokens", None)  # google's access tokens


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "calls.txt"
    path.touch()
    monkeypatch.setenv("CALENDAR_CALLS", str(path))
    return path


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "plugins"
    write(root, "home-calendar", "Home calendar", ANSWERS)
    write(root, "work-calendar", "Work calendar", FAILS)
    write(root, "slow-calendar", "Slow calendar", SLOW)
    write(root, "odd-calendar", "Odd calendar", NONSENSE)
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(root))
    monkeypatch.setenv("GLUEOS_TIMEZONE", "Europe/Madrid")
    return root


@pytest.fixture
async def client(folder: Path, make_client: MakeClient) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client() as c:
        yield c


async def turn_on(client: httpx.AsyncClient, *plugin_ids: str) -> None:
    for plugin_id in plugin_ids:
        on = await client.post(f"/api/v1/plugins/{plugin_id}/enable", json={})
        assert on.status_code == 204, on.text


async def events(client: httpx.AsyncClient, first: str, last: str) -> dict[str, Any]:
    got = await client.get("/api/v1/calendar/events", params={"from": first, "to": last})
    assert got.status_code == 200, got.text
    return got.json()


async def test_no_plugin_with_the_trigger_answers_nothing(client: httpx.AsyncClient) -> None:
    assert await events(client, "2026-12-01", "2026-12-31") == {
        "timezone": "Europe/Madrid", "providers": [], "events": []}  # fmt: skip


async def test_events_of_the_range_by_start_with_who_gave_them(
    client: httpx.AsyncClient, calls: Path, conn: sqlite3.Connection
) -> None:
    await turn_on(client, "home-calendar")
    got = await events(client, "2026-12-22", "2026-12-22")
    (provider,) = got["providers"]
    assert provider | {"space_id": None} == {
        "plugin_id": "home-calendar", "space_id": None, "name": "Home calendar", "ok": True,
        "error": None}  # fmt: skip
    assert [e["id"] for e in got["events"]] == ["trip", "dentist", "lunch"]  # all-day first
    dentist = got["events"][1]
    assert dentist == {"plugin_id": "home-calendar", "space_id": provider["space_id"],
                       "id": "dentist", "title": "Dentist", "start": "2026-12-22T09:30",
                       "end": "2026-12-22T10:00", "all_day": False, "location": "Calle Mayor 4",
                       "url": None, "note_ids": []}  # fmt: skip
    assert calls.read_text() == "2026-12-22 2026-12-22\n"
    # the run is recorded, idle: a read for the calendar on screen, not something done
    (run,) = conn.execute("SELECT trigger, status, idle FROM runs WHERE plugin_id = ?",
                          ("home-calendar",))  # fmt: skip
    assert tuple(run) == ("calendar_events", "ok", 1)


async def test_the_same_range_again_is_kept_for_a_minute(
    client: httpx.AsyncClient, calls: Path
) -> None:
    await turn_on(client, "home-calendar")
    await events(client, "2026-12-01", "2026-12-31")
    await events(client, "2026-12-01", "2026-12-31")
    await events(client, "2026-12-22", "2026-12-22")
    assert calls.read_text().splitlines() == ["2026-12-01 2026-12-31", "2026-12-22 2026-12-22"]


async def test_a_failing_slow_or_odd_plugin_is_reported_beside_the_others_events(
    client: httpx.AsyncClient, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calendar, "TIMEOUT_SECONDS", 0.3)
    await turn_on(client, "home-calendar", "work-calendar", "slow-calendar", "odd-calendar")
    started = datetime.now()
    got = await events(client, "2026-12-22", "2026-12-22")
    assert (datetime.now() - started).total_seconds() < 1.2  # the slow one is not waited for
    said = {p["plugin_id"]: (p["ok"], p["error"]) for p in got["providers"]}
    assert said == {
        "home-calendar": (True, None),
        "work-calendar": (False, "Work calendar could not be reached"),
        "slow-calendar": (False, "It did not answer within 0.3 seconds"),
        "odd-calendar": (False, "The calendar answered something other than a list of events"),
    }
    assert [e["id"] for e in got["events"]] == ["trip", "dentist", "lunch"]
    listed = (await client.get("/api/v1/plugins")).json()
    health = {p["id"]: p["health"]["state"] for p in listed}
    assert (health["home-calendar"], health["work-calendar"]) == ("ok", "failed")


async def test_a_note_made_from_an_event_is_linked_until_archived(
    client: httpx.AsyncClient, calls: Path
) -> None:
    await turn_on(client, "home-calendar")
    props = {"event": {"plugin": "home-calendar", "id": "lunch", "title": "Lunch with Laura",
                       "start": "2026-12-22T13:30", "end": "2026-12-22T15:00"}}  # fmt: skip
    made = []
    for _ in range(2):
        note = await client.post("/api/v1/objects", json={"kind": "note",
                                                          "title": "Lunch with Laura",
                                                          "props": props})  # fmt: skip
        assert note.status_code in (200, 201), note.text
        made.append(note.json()["id"])
    other = {"event": {**props["event"], "plugin": "work-calendar"}}  # same id, another calendar
    await client.post("/api/v1/objects", json={"kind": "note", "props": other})
    got = await events(client, "2026-12-22", "2026-12-22")
    linked = {e["id"]: e["note_ids"] for e in got["events"]}
    assert linked == {"trip": [], "dentist": [], "lunch": made[::-1]}  # newest first
    archived = await client.patch(f"/api/v1/objects/{made[1]}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    got = await events(client, "2026-12-22", "2026-12-22")
    assert {e["id"]: e["note_ids"] for e in got["events"]}["lunch"] == [made[0]]


@pytest.mark.parametrize(
    ("first", "last"),
    [("2026-12-31", "2026-12-01"), ("2026-01-01", "2026-12-31"), ("2026-13-01", "2026-12-31")],
)
async def test_a_bad_range_is_a_422(client: httpx.AsyncClient, first: str, last: str) -> None:
    got = await client.get("/api/v1/calendar/events", params={"from": first, "to": last})
    assert got.status_code == 422


# --- google-calendar answers it ---


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    fake = Google()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, r: fake.respond(r))
    monkeypatch.setenv("GLUEOS_TIMEZONE", "Europe/Madrid")
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    fake.held = {e["id"]: e for e in (
        event(1, "Dentist", "2026-11-03T09:30:00+01:00", "2026-11-03T10:00:00+01:00",
              location="Clínica Sonrisa", htmlLink="https://www.google.com/calendar/event?eid=e1"),
        event(2, "Lunch with Laura", "2026-12-22T13:30:00+01:00", "2026-12-22T15:00:00+01:00"),
        event(3, "Holidays", "2026-12-24", "2026-12-27"),
        event(4, "Gone", "2026-12-22T18:00:00+01:00", "2026-12-22T19:00:00+01:00",
              status="cancelled"),
        event(5, "", "2026-12-23T07:00:00Z", "2026-12-23T08:00:00Z"),
    )}  # fmt: skip
    return fake


def answer(conn: sqlite3.Connection, first: str, last: str) -> Any:
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == "google-calendar"]
    registry.install(conn, manifest)
    registry.enable(conn, "google-calendar", dict(SECRETS))
    result, _ = runtime.run_plugin(
        conn, "google-calendar", calendar.TRIGGER, {"from": first, "to": last},
        plugins_dir=PLUGINS, policy=Policy(timezone=MADRID),
    )  # fmt: skip
    return result


def test_google_answers_any_range_past_days_included(
    conn: sqlite3.Connection, google: Google
) -> None:
    got = answer(conn, "2026-11-01", "2026-12-31")
    assert got == [
        {"id": "e1", "title": "Dentist", "start": "2026-11-03T09:30", "end": "2026-11-03T10:00",
         "all_day": False, "location": "Clínica Sonrisa",
         "url": "https://www.google.com/calendar/event?eid=e1"},
        {"id": "e2", "title": "Lunch with Laura", "start": "2026-12-22T13:30",
         "end": "2026-12-22T15:00", "all_day": False},
        {"id": "e5", "title": "(no title)", "start": "2026-12-23T08:00", "end": "2026-12-23T09:00",
         "all_day": False},  # UTC read in Madrid
        {"id": "e3", "title": "Holidays", "start": "2026-12-24", "end": "2026-12-26",
         "all_day": True},  # Google's end is the day after the last
    ]  # fmt: skip
    (listing,) = [c for c in google.api() if c.method == "GET"]
    asked = dict(listing.url.params)
    assert (asked["timeMin"], asked["timeMax"]) == (
        "2026-11-01T00:00:00+01:00", "2027-01-01T00:00:00+01:00")  # fmt: skip
    assert not [c for c in google.api() if c.method != "GET"]  # a read: nothing is written
    for found in got:
        assert validate_calendar_event(found) == []


def test_google_follows_the_next_page(conn: sqlite3.Connection, google: Google) -> None:
    pages = iter([{"items": [google.held["e2"]], "nextPageToken": "p2"},
                  {"items": [google.held["e3"]]}])  # fmt: skip
    google.listing = lambda query: next(pages)
    got = answer(conn, "2026-12-01", "2026-12-31")
    assert [e["id"] for e in got] == ["e2", "e3"]
    listings = [c for c in google.api() if c.method == "GET"]
    assert [c.url.params.get("pageToken") for c in listings] == [None, "p2"]


async def test_the_route_reads_google_and_a_revoked_token_is_said(
    google: Google, make_client: MakeClient
) -> None:
    async with make_client() as client:
        on = await client.post("/api/v1/plugins/google-calendar/enable",
                               json={"config": dict(SECRETS)})  # fmt: skip
        assert on.status_code == 200, on.text  # with the check (PST.12)
        got = await events(client, "2026-12-22", "2026-12-22")
        assert [(e["plugin_id"], e["id"]) for e in got["events"]] == [("google-calendar", "e2")]
        assert [p["name"] for p in got["providers"]] == ["Google Calendar"]
        calendar.forget()
        google.refresh_token = "another"
        google.live = None
        assert sys.modules.pop("glueos_plugin_google_calendar_tokens", None) is not None
        got = await events(client, "2026-12-22", "2026-12-22")
        (provider,) = got["providers"]
        assert provider["ok"] is False and "refresh token" in provider["error"]
        assert got["events"] == []
