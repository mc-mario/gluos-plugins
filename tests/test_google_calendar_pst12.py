"""PST.12 (gluos #3179): google-calendar's page reads the account's calendars as the choices of
``calendars`` (several), says whether the account answers, and moves the ``calendar_id`` an
earlier version saved into ``calendars``.

The repo's real plugin, database and runtime, and the core's own check and options runs (what the
page asks); only Google's HTTP edge is faked, by ``Google`` of ``test_google_calendar_plugin``.
"""

import copy
import json
import sqlite3
import sys
from typing import Any

import httpx
import pytest

from glueos.plugins import check as checks
from glueos.plugins import options as choices
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.test_google_calendar_plugin import ID, MADRID, PLUGINS, SECRETS, Google, event, run

CALENDARS = [
    {"id": "family@group.calendar.google.com", "summary": "Family", "summaryOverride": "Home",
     "accessRole": "writer"},
    {"id": "ana@example.com", "summary": "Ana", "accessRole": "owner", "primary": True},
    {"id": "es.spain#holiday@group.v.calendar.google.com", "summary": "Holidays in Spain",
     "accessRole": "reader"},
    {"id": "boss@example.com", "summary": "Boss", "accessRole": "freeBusyReader"},
]  # fmt: skip


def manifest() -> dict[str, Any]:
    return json.loads((PLUGINS / ID / "plugin.json").read_text())


def before_pst12() -> dict[str, Any]:
    """The manifest as 0.2.2 had it: one ``calendar_id``, no page of its own."""
    old = copy.deepcopy(manifest())
    old["version"], old["requires"]["gluos"] = "0.2.2", ">=1.0.0 <2.0.0"
    for key in ("config_moves", "config_page"):
        del old[key]
    old["triggers"] = [t for t in old["triggers"] if t["type"] not in ("check", "options")]
    props = old["config_schema"]["properties"]
    del props["calendars"]
    props["calendar_id"] = {"title": "Calendar", "type": "string", "minLength": 1,
                            "maxLength": 300, "default": "primary"}  # fmt: skip
    return old


@pytest.fixture(autouse=True)
def fresh_tokens() -> None:
    sys.modules.pop("glueos_plugin_google_calendar_tokens", None)  # the in-memory access tokens


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    fake = Google()
    fake.calendars = copy.deepcopy(CALENDARS)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, r: fake.respond(r))
    monkeypatch.setenv("GLUEOS_TIMEZONE", "Europe/Madrid")
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, google: Google, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    registry.install(conn, manifest())
    registry.enable(conn, ID, dict(SECRETS))


def check(conn: sqlite3.Connection, cleared: tuple[str, ...] = (), **typed: Any) -> checks.Check:
    plugin, config = checks.prepare(conn, ID, None, typed or None, list(cleared))
    return checks.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy(timezone=MADRID))


def offered(conn: sqlite3.Connection, query: str = "", cleared: tuple[str, ...] = ()) -> Any:
    body = choices.OptionsIn(setting="calendars", query=query, clear_secrets=list(cleared))
    plugin, config = choices.prepare_options(conn, ID, None, body)
    return choices.run(conn, plugin, config, "calendars", query, plugins_dir=PLUGINS,
                       policy=Policy(timezone=MADRID))  # fmt: skip


def test_the_page_offers_the_calendars_groups_the_client_and_folds_the_old_token() -> None:
    found = manifest()
    assert found["requires"]["gluos"] == ">=1.9.0 <2.0.0"
    assert {"type": "check"} in found["triggers"] and {"type": "options"} in found["triggers"]
    props = found["config_schema"]["properties"]
    assert list(props) == ["client_id", "client_secret", "refresh_token", "calendars"]
    assert props["calendars"]["type"] == "array" and props["calendars"]["maxItems"] == 20
    assert props["client_id"]["title"] == "Client ID"
    assert "https://console.cloud.google.com/apis/credentials" in props["client_id"]["description"]
    assert found["config_moves"] == [{"from": ["calendar_id"], "to": "calendars"}]
    assert found["config_page"] == {
        "groups": [
            {"id": "client", "title": "Your Google client",
             "settings": ["client_id", "client_secret"]},
            {"id": "calendars", "title": "Calendars", "settings": ["calendars"]},
        ],
        "settings": {"calendars": {"options": {}}, "refresh_token": {"advanced": True}},
    }  # fmt: skip
    assert choices.manifest_problems(found) == []


def test_the_calendar_saved_before_moves_into_the_list_and_is_the_one_read(
    conn: sqlite3.Connection, google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    registry.install(conn, before_pst12())
    registry.enable(conn, ID, {**SECRETS, "calendar_id": "family@group.calendar.google.com"})
    registry.install(conn, manifest())
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None and plugin.enabled
    _, config = checks.prepare(conn, ID, None)
    assert config["calendars"] == ["family@group.calendar.google.com"]
    assert "calendar_id" not in config and config["refresh_token"] == SECRETS["refresh_token"]
    run(conn, "upcoming")
    assert google.asked()[-1] == "GET /family@group.calendar.google.com/events"


def test_the_default_primary_saved_before_is_the_main_calendar_offered(
    conn: sqlite3.Connection, google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    registry.install(conn, before_pst12())
    registry.enable(conn, ID, {**SECRETS, "calendar_id": "primary"})
    registry.install(conn, manifest())
    _, config = checks.prepare(conn, ID, None)
    assert config["calendars"] == ["primary"]
    got = offered(conn)
    assert [o.value for o in got.options if o.detail == "primary"] == ["primary"]


def test_the_options_are_the_accounts_calendars_the_main_one_first(
    conn: sqlite3.Connection, installed: None, google: Google
) -> None:
    got = offered(conn)
    assert [(o.value, o.label, o.detail) for o in got.options] == [
        ("primary", "Ana", "primary"),
        ("family@group.calendar.google.com", "Home", None),
        ("es.spain#holiday@group.v.calendar.google.com", "Holidays in Spain", None),
    ]  # one whose events cannot be read (free and busy only) is left out
    assert got.more is False
    assert [c.method for c in google.api()] == ["GET"]  # one read, nothing written
    assert offered(conn, "hol").options == got.options  # no search: every calendar, always


def test_not_connected_the_options_say_to_connect_first_and_google_is_not_asked(
    conn: sqlite3.Connection, installed: None, google: Google
) -> None:
    got = offered(conn, cleared=("refresh_token",))
    assert isinstance(got, choices.Failure)
    assert got.words == "Connect your Google account first, then choose your calendars"
    assert google.calls == []


def test_an_access_given_before_the_list_was_asked_for_says_to_connect_again(
    conn: sqlite3.Connection, installed: None, google: Google
) -> None:
    google.scoped = False
    got = offered(conn)
    assert isinstance(got, choices.Failure) and "connect it again" in (got.words or "")
    said = check(conn)
    assert said.ok is False and said.problems == []
    assert said.parts[0].says == (
        "Connect your Google account again to let Gluos read your calendars")  # fmt: skip
    assert run(conn, "upcoming")["events"] == []  # events still read meanwhile


def test_the_check_says_whose_account_it_is_and_how_many_calendars(
    conn: sqlite3.Connection, installed: None, google: Google
) -> None:
    said = check(conn)
    assert said.ok is True and said.problems == []
    (part,) = said.parts
    assert (part.id, part.title) == ("account", "Your account")
    assert part.says == "Connected as ana@example.com, 3 calendars to read"
    google.calendars = [CALENDARS[1]]
    assert check(conn).parts[0].says == "Connected as ana@example.com, one calendar to read"


@pytest.mark.parametrize(
    ("typed", "says", "problems"),
    [
        ({"refresh_token": None}, "Connect your Google account", []),
        ({"refresh_token": "1//0g-revoked"},
         "Google ended the access: connect your Google account again", []),
        ({"client_secret": "GOCSPX-wrong"}, "Google refused the client", ["client_secret"]),
        ({"client_id": "999-other.apps.googleusercontent.com"}, "Google refused the client",
         ["client_id"]),
    ],
)  # fmt: skip
def test_the_check_says_what_to_do_and_names_the_client_only_when_google_does(
    conn: sqlite3.Connection,
    installed: None,
    google: Google,
    typed: dict[str, Any],
    says: str,
    problems: list[str],
) -> None:
    if typed.get("refresh_token", "") is None:
        said = check(conn, cleared=("refresh_token",))
    else:
        said = check(conn, **typed)
    assert said.ok is False and said.parts[0].says == says
    assert [p.key for p in said.problems] == problems
    text = json.dumps(said.model_dump())
    assert not any(secret in text for secret in (*SECRETS.values(), "GOCSPX-wrong"))


def test_google_out_of_reach_is_said_in_the_part(
    conn: sqlite3.Connection, installed: None, google: Google
) -> None:
    google.down = True
    said = check(conn)
    assert said.ok is False and said.parts[0].says == "Google could not be reached"


def test_each_chosen_calendar_is_read_and_a_new_event_goes_to_the_first(
    conn: sqlite3.Connection, installed: None, google: Google
) -> None:
    from glueos.domain import autonomy

    autonomy.set_tier(conn, "google_calendar_write", "auto", Policy())
    family = "family@group.calendar.google.com"
    google.held = {
        "e1": event(1, "Dentist", "2026-12-11T09:30:00+01:00", "2026-12-11T10:00:00+01:00",
                    calendar="primary"),
        "e2": event(2, "School play", "2026-12-10T18:00:00+01:00", "2026-12-10T19:00:00+01:00",
                    calendar=family),
        "e3": event(3, "Shared", "2026-12-12T12:00:00+01:00", "2026-12-12T13:00:00+01:00"),
    }  # fmt: skip  # e3 has no calendar: both answer it, it is listed once
    registry.enable(conn, ID, {**SECRETS, "calendars": [family, "primary"]})
    got = run(conn, "upcoming", days=7)
    assert [e["id"] for e in got["events"]] == ["e2", "e1", "e3"]
    assert [e["id"] for e in run(conn, "upcoming", days=7, limit=2)["events"]] == ["e2", "e1"]
    found, _ = runtime.run_plugin(conn, ID, {"type": "calendar_events"},
                                  {"from": "2026-12-10", "to": "2026-12-12"}, plugins_dir=PLUGINS,
                                  policy=Policy(timezone=MADRID))  # fmt: skip
    assert [e["id"] for e in found] == ["e2", "e1", "e3"]
    added = run(conn, "add_event", summary="Cena", start="2026-12-13T21:00")
    assert added["added"] is True
    assert google.asked()[-1] == f"POST /{family}/events"
    registry.enable(conn, ID, {**SECRETS, "calendars": []})
    run(conn, "upcoming")
    assert google.asked()[-1] == "GET /primary/events"
