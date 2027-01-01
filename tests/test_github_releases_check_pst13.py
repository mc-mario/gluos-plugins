"""PST.13: GitHub releases' settings page checks its token, when one is set, and says as whom.

The repo's real plugin, database and runtime, asked as the server asks them (``check.run``).
GitHub is faked as ``tests/test_github_releases.py`` fakes it (``urllib.request.urlopen``), with
its ``GET /user``; no test opens a socket.
"""

import email.message
import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from glueos import validation
from glueos.plugins import check, registry
from glueos.policy import Policy
from tests.test_github_releases import API, ID, SOLID, GitHub, Response

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
TOKEN = "ghp_secret"
ENTERPRISE = "https://ghe.example.com/api/v3"


class Asked(GitHub):
    """The fake GitHub, answering ``/user`` as ``then`` says (``ok``, ``down``, ``limit``,
    ``error``, ``not-github``) and keeping each timeout."""

    def __init__(self) -> None:
        super().__init__()
        self.then = "ok"
        self.timeouts: list[float | None] = []

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.timeouts.append(timeout)
        if not request.full_url.endswith("/user"):
            return super().__call__(request, timeout)
        self.requests.append(request)
        if self.then == "down":
            raise urllib.error.URLError("unreachable")
        if self.then in ("limit", "error"):
            head = email.message.Message()
            head["X-RateLimit-Remaining"] = "0" if self.then == "limit" else "40"
            code = 403 if self.then == "limit" else 502
            raise urllib.error.HTTPError(request.full_url, code, "no", head, io.BytesIO(b""))
        if self.then == "not-github":
            raise self.error(request, 404)
        if request.get_header("Authorization") != f"Bearer {TOKEN}":
            raise self.error(request, 401)
        return Response({"login": "mario", "id": 1}, None)


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Asked:
    fake = Asked()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(
    conn: sqlite3.Connection, asked: Asked, monkeypatch: pytest.MonkeyPatch
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"repositories": [SOLID], "token": TOKEN})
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


def test_the_page_has_two_groups_a_fold_and_a_check() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.2.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [
            {"id": "repositories", "title": "Repositories", "settings": ["repositories"]},
            {"id": "github", "title": "GitHub", "settings": ["token", "api_address"]},
        ],
        "settings": {"api_address": {"advanced": True}},
    }
    props = m["config_schema"]["properties"]
    assert props["token"]["title"] == "Read-only token"
    assert "https://github.com/settings/tokens" in props["token"]["description"]
    assert props["api_address"]["title"] == "GitHub address of the API"
    assert validation.validate_manifest(m) == []


def test_a_token_says_as_whom(installed: sqlite3.Connection, asked: Asked) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert parts(found) == {"github": (True, "Connected as mario")}
    assert [r.full_url for r in asked.requests] == [f"{API}/user"]
    assert asked.timeouts == [6]


def test_no_token_is_ok_and_asks_nothing(installed: sqlite3.Connection, asked: Asked) -> None:
    found = checked(installed, token=None)
    assert found.ok
    assert parts(found) == {
        "github": (True, "No token: it reads public repositories, 60 reads an hour")
    }
    assert asked.requests == []


def test_a_refused_token_is_a_problem_under_it(installed: sqlite3.Connection) -> None:
    found = checked(installed, token="ghp_wrong")
    assert parts(found) == {"github": (False, "It does not take the token")}
    assert list(problems(found)) == ["token"]
    assert "https://github.com/settings/tokens" in problems(found)["token"]
    assert "ghp_wrong" not in found.model_dump_json()


@pytest.mark.parametrize(
    ("then", "says"),
    [
        ("down", "GitHub does not answer: try again in a while"),
        ("limit", "GitHub's hourly limit is used up: try again later"),
        ("error", "GitHub answers with an error: try again in a while"),
    ],
)
def test_github_down_or_busy_is_no_setting_s_fault(
    installed: sqlite3.Connection, asked: Asked, then: str, says: str
) -> None:
    asked.then = then
    found = checked(installed)
    assert parts(found) == {"github": (False, says)}
    assert found.problems == []


@pytest.mark.parametrize("then", ["down", "not-github"])
def test_nothing_at_an_own_address_is_a_problem_under_it(
    installed: sqlite3.Connection, asked: Asked, then: str
) -> None:
    asked.then = then
    found = checked(installed, api_address=ENTERPRISE)
    assert list(problems(found)) == ["api_address"]
    assert [r.full_url for r in asked.requests] == [f"{ENTERPRISE}/user"]
    assert "ghe.example.com" not in found.model_dump_json()


def test_the_check_saves_nothing_and_its_answer_holds_no_token(
    installed: sqlite3.Connection, asked: Asked
) -> None:
    def kept() -> list[Any]:
        return [
            [tuple(r) for r in installed.execute(f"SELECT * FROM {t}")]
            for t in ("plugin_records", "surfaces", "source_health")
        ]

    before = kept()
    found = checked(installed)
    assert kept() == before
    assert TOKEN not in found.model_dump_json()
    assert not any("/repos/" in r.full_url for r in asked.requests)
