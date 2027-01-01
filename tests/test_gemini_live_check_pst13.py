"""PST.13: Gemini Live's settings page checks its key and its model with one read of the model.

The repo's real plugin, database and runtime, asked as the server asks them (``check.run``).
Gemini's REST API is faked at ``urllib.request.urlopen``, with the error bodies of Google's APIs;
no test opens a socket.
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

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "gemini-live"
KEY = "AIza-secret-key"
REST = "https://generativelanguage.googleapis.com"
LIVE = {"name": "models/gemini-live-1", "supportedGenerationMethods": ["bidiGenerateContent"]}


def google_error(code: int, status: str, reason: str | None = None) -> bytes:
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    error = {"code": code, "message": "no", "status": status, "details": details if reason else []}
    return json.dumps({"error": error}).encode()


class Gemini:
    """Answers ``GET /{version}/models/{model}`` for the models it has, with its key alone;
    ``then`` is ``ok``, ``down``, ``busy`` or ``quota``."""

    def __init__(self) -> None:
        self.models = {
            "gemini-live-1": LIVE,
            "gemini-text-1": {
                "name": "models/gemini-text-1",
                "supportedGenerationMethods": ["generateContent"],
            },
        }
        self.then = "ok"
        self.asked: list[urllib.request.Request] = []
        self.timeouts: list[float | None] = []

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.asked.append(request)
        self.timeouts.append(timeout)
        url = request.full_url
        if self.then == "down":
            raise urllib.error.URLError("unreachable")
        if self.then == "busy":
            raise self.error(url, 503, google_error(503, "UNAVAILABLE"))
        if self.then == "quota":
            raise self.error(url, 429, google_error(429, "RESOURCE_EXHAUSTED"))
        if request.get_header("X-goog-api-key") != KEY:
            raise self.error(url, 400, google_error(400, "INVALID_ARGUMENT", "API_KEY_INVALID"))
        model = url.rsplit("/models/", 1)[1]
        if model not in self.models:
            raise self.error(url, 404, google_error(404, "NOT_FOUND"))
        return io.BytesIO(json.dumps(self.models[model]).encode())

    @staticmethod
    def error(url: str, code: int, body: bytes) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(url, code, "no", email.message.Message(), io.BytesIO(body))


@pytest.fixture
def gemini(monkeypatch: pytest.MonkeyPatch) -> Gemini:
    fake = Gemini()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(
    conn: sqlite3.Connection, gemini: Gemini, monkeypatch: pytest.MonkeyPatch
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"api_key": KEY})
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
    assert m["version"] == "0.3.0" and m["requires"]["gluos"] == ">=1.9.0 <2.0.0"
    assert m["capabilities"] == ["external:gemini_live"]
    assert m["config_page"] == {
        "groups": [
            {"id": "gemini", "title": "Gemini", "settings": ["api_key", "model", "api_version"]},
            {"id": "voice", "title": "Voice", "settings": ["voice", "language"]},
        ],
        "settings": {"api_version": {"advanced": True}},
    }
    props = m["config_schema"]["properties"]
    titles = [props[k]["title"] for k in ("api_key", "model", "api_version", "language")]
    assert titles == ["Gemini API key", "Live model", "API version", "Language"]
    assert "https://aistudio.google.com/apikey" in props["api_key"]["description"]
    assert validation.validate_manifest(m) == []


def test_a_key_taken_and_a_live_model_known_is_connected(
    installed: sqlite3.Connection, gemini: Gemini
) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert parts(found) == {"gemini": (True, "Connected")}
    (asked,) = gemini.asked
    assert asked.full_url == f"{REST}/v1beta/models/gemini-live-1"
    assert KEY not in asked.full_url and gemini.timeouts == [6]


def test_the_version_and_a_prefixed_model_are_asked_as_saved(
    installed: sqlite3.Connection, gemini: Gemini
) -> None:
    assert checked(installed, model="models/gemini-live-1", api_version="v1alpha").ok
    assert gemini.asked[0].full_url == f"{REST}/v1alpha/models/gemini-live-1"


def test_a_refused_key_is_a_problem_under_it(installed: sqlite3.Connection) -> None:
    found = checked(installed, api_key="AIza-wrong")
    assert parts(found) == {"gemini": (False, "It does not take the key")}
    assert list(problems(found)) == ["api_key"]
    assert "https://aistudio.google.com/apikey" in problems(found)["api_key"]
    assert "AIza-wrong" not in found.model_dump_json()


@pytest.mark.parametrize(
    ("model", "says"),
    [("gemini-live-9", "It does not know the model"),
     ("gemini-text-1", "The model does not talk live")],
)  # fmt: skip
def test_a_model_gemini_does_not_know_or_that_does_not_talk_live_is_under_the_model(
    installed: sqlite3.Connection, model: str, says: str
) -> None:
    found = checked(installed, model=model)
    assert parts(found) == {"gemini": (False, says)}
    assert list(problems(found)) == ["model"]


@pytest.mark.parametrize(
    ("then", "says"),
    [
        ("down", "Gemini does not answer: try again in a while"),
        ("busy", "Gemini answers with an error: try again in a while"),
        ("quota", "The key has no quota left now: try again later"),
    ],
)
def test_gemini_down_or_failing_is_no_setting_s_fault(
    installed: sqlite3.Connection, gemini: Gemini, then: str, says: str
) -> None:
    gemini.then = then
    found = checked(installed)
    assert parts(found) == {"gemini": (False, says)} and found.problems == []


def test_a_missing_key_is_a_problem_with_no_call(
    installed: sqlite3.Connection, gemini: Gemini
) -> None:
    found = checked(installed, api_key=" ")
    assert parts(found) == {"gemini": (False, "No API key")}
    assert list(problems(found)) == ["api_key"] and gemini.asked == []


def test_the_check_saves_nothing_and_its_answer_holds_no_key(
    installed: sqlite3.Connection, gemini: Gemini
) -> None:
    def kept() -> list[Any]:
        return [
            [tuple(r) for r in installed.execute(f"SELECT * FROM {t}")]
            for t in ("plugin_records", "objects", "source_health")
        ]

    before = kept()
    found = checked(installed)
    assert kept() == before and KEY not in found.model_dump_json()
