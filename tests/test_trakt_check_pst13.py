"""PST.13: Trakt's settings page checks its client ID and its sign-in, and says as whom.

The repo's real plugin, database and runtime, asked as the server asks them (``check.run``). Trakt
is faked as ``tests/test_trakt_plugin.py`` fakes it (``urllib.request.urlopen``), with
``/users/me`` and the public ``/genres/movies`` of its published contract; no test opens a socket.
"""

import json
import socket
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from glueos import validation
from glueos.plugins import check, oauth, registry
from glueos.policy import Policy
from tests.test_trakt_plugin import CLIENT, TOKEN, FakeTrakt, sign_in

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "trakt"


class Trakt(FakeTrakt):
    """FakeTrakt, plus who the token is (``/users/me``), a public list any valid client ID reads,
    a client ID it deleted (403) and ``down`` when nothing answers."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.timeouts: list[float | None] = []

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.timeouts.append(timeout)
        if self.down:
            self.calls.append(request)
            raise urllib.error.URLError("unreachable")
        if request.get_header("Trakt-api-key") != CLIENT:
            self.calls.append(request)
            raise self.error(403, {})
        if urlsplit(request.full_url).path == "/genres/movies":
            self.calls.append(request)
            assert not request.has_header("Authorization")
            if self.refuse:
                raise self.error(*self.refuse.pop(0))
            return self.reply(json.dumps([{"name": "Action", "slug": "action"}]).encode())
        return super().urlopen(request, timeout)

    def read(self, path: str, query: dict[str, str]) -> Any:
        if path == "/users/me":
            return {"username": "mario", "private": False, "name": "Mario", "ids": {"slug": "m"}}
        return super().read(path, query)

    def paths(self) -> list[str]:
        return [urlsplit(c.full_url).path for c in self.calls]


@pytest.fixture
def trakt(monkeypatch: pytest.MonkeyPatch) -> Trakt:
    fake = Trakt()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(
    conn: sqlite3.Connection, trakt: Trakt, monkeypatch: pytest.MonkeyPatch
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"client_id": CLIENT})
    return conn


def checked(conn: sqlite3.Connection, **typed: Any) -> check.Check:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in {**(plugin.config or {}), **typed}.items() if v is not None}
    return check.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def parts(found: check.Check) -> dict[str, tuple[bool, str]]:
    return {p.id: (p.ok, p.says) for p in found.parts}


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def test_the_page_has_its_group_and_a_check() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.4.0" and m["requires"] == {"gluos": ">=1.10.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [{"id": "trakt", "title": "Trakt", "settings": ["client_id"]}]
    }
    client = m["config_schema"]["properties"]["client_id"]
    assert client["title"] == "Client ID" and client["writeOnly"] is True
    assert "https://app.trakt.tv/settings/apps/api" in client["description"]
    assert validation.validate_manifest(m) == []


def test_signed_in_it_says_as_whom(installed: sqlite3.Connection, trakt: Trakt) -> None:
    sign_in(installed)
    found = checked(installed)
    assert found.ok and found.problems == []
    assert parts(found) == {"trakt": (True, "Connected as mario")}
    assert trakt.paths() == ["/users/me"] and trakt.timeouts == [6]


def test_not_signed_in_it_asks_to_connect_after_trakt_took_the_client_id(
    installed: sqlite3.Connection, trakt: Trakt
) -> None:
    found = checked(installed)
    assert parts(found) == {"trakt": (False, "Connect your Trakt account")}
    assert found.problems == [] and not found.ok
    assert trakt.paths() == ["/genres/movies"]


@pytest.mark.parametrize("signed_in", [False, True])
def test_a_refused_client_id_is_a_problem_under_it(
    installed: sqlite3.Connection, trakt: Trakt, signed_in: bool
) -> None:
    if signed_in:
        sign_in(installed)
    found = checked(installed, client_id="a-deleted-app")
    assert parts(found) == {"trakt": (False, "It does not take the Client ID")}
    assert list(problems(found)) == ["client_id"]
    assert "https://app.trakt.tv/settings/apps/api/new" in problems(found)["client_id"]
    assert "a-deleted-app" not in found.model_dump_json()


def test_a_refused_sign_in_asks_to_connect_again_with_no_setting_at_fault(
    installed: sqlite3.Connection, trakt: Trakt
) -> None:
    sign_in(installed)
    trakt.token = "another-token"
    found = checked(installed)
    assert parts(found) == {"trakt": (False, "Trakt ended the sign-in: press Connect again")}
    assert found.problems == []
    assert TOKEN not in found.model_dump_json()


def test_nothing_answering_is_no_setting_s_fault(
    installed: sqlite3.Connection, trakt: Trakt
) -> None:
    sign_in(installed)
    trakt.down = True
    found = checked(installed)
    assert parts(found) == {"trakt": (False, "Trakt does not answer: try again in a while")}
    assert found.problems == []


@pytest.mark.parametrize("code", [429, 500, 503])
def test_trakt_failing_is_no_setting_s_fault(
    installed: sqlite3.Connection, trakt: Trakt, code: int
) -> None:
    trakt.refuse = [(code, {})]
    found = checked(installed)
    assert parts(found) == {"trakt": (False, "Trakt answers with an error: try again in a while")}
    assert found.problems == []


def test_a_missing_client_id_is_a_problem_with_no_call(
    installed: sqlite3.Connection, trakt: Trakt
) -> None:
    found = checked(installed, client_id="  ")
    assert parts(found) == {"trakt": (False, "No Client ID")}
    assert list(problems(found)) == ["client_id"] and trakt.calls == []


def test_the_check_saves_nothing_and_its_answer_holds_no_secret(
    installed: sqlite3.Connection, trakt: Trakt
) -> None:
    sign_in(installed)
    before = [
        [tuple(r) for r in installed.execute(f"SELECT * FROM {t}")]
        for t in ("plugin_records", "objects", "source_health")
    ]
    found = checked(installed)
    after = [
        [tuple(r) for r in installed.execute(f"SELECT * FROM {t}")]
        for t in ("plugin_records", "objects", "source_health")
    ]
    assert before == after
    said = found.model_dump_json()
    assert CLIENT not in said and TOKEN not in said
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None and plugin.config == {"client_id": CLIENT}
    view = oauth.view(installed, plugin)
    assert view is not None and view.state == "connected"
