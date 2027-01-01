"""PST.13: Karakeep's settings page says whether it is connected, and as whom, or which setting is
wrong. The repo's real plugin, database and runtime, asked as the server asks it
(``check.run``). Only the HTTP edge is faked (``urllib.request.urlopen``), answering
``GET /api/v1/users/me`` as Karakeep's OpenAPI spec does; no test opens a socket."""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from glueos import validation
from glueos.plugins import check, registry
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "karakeep"
BASE, KEY = "http://192.168.1.20:3000", "ak2_karakeep-secret-key-123"


class Answer(io.BytesIO):
    status = 200

    def __enter__(self) -> "Answer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Karakeep:
    """``behaves``: ok | down | not-karakeep | no-route | failing | fenced; a key other than
    ``KEY`` is refused with 401 as Karakeep does."""

    def __init__(self) -> None:
        self.behaves = "ok"
        self.asked: list[str] = []
        self.timeouts: list[float | None] = []

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> Answer:
        self.asked.append(f"{request.get_method()} {request.full_url}")
        self.timeouts.append(timeout)
        url = request.full_url
        if self.behaves == "down":
            raise urllib.error.URLError("connection refused")
        if self.behaves == "not-karakeep":
            return Answer(b"<html>a router</html>")
        if self.behaves == "no-route":
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), io.BytesIO(b"{}"))
        if self.behaves == "failing":
            raise urllib.error.HTTPError(url, 500, "Oops", Message(), io.BytesIO(b"{}"))
        if self.behaves == "fenced":
            said = Message()
            said["X-Gluos-Refused"] = "192.168.1.20"
            raise urllib.error.HTTPError(url, 403, "Forbidden", said, io.BytesIO(b""))
        if request.get_header("Authorization") != f"Bearer {KEY}":
            raise urllib.error.HTTPError(url, 401, "Unauthorized", Message(),
                                         io.BytesIO(b"Unauthorized"))  # fmt: skip
        assert url == f"{BASE}/api/v1/users/me", url
        me = {"id": "u1", "name": "Mario", "email": "mario@example.com"}
        return Answer(json.dumps(me).encode())


@pytest.fixture
def karakeep(monkeypatch: pytest.MonkeyPatch) -> Karakeep:
    fake = Karakeep()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
              karakeep: Karakeep) -> sqlite3.Connection:  # fmt: skip
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE, "api_key": KEY})
    return conn


def checked(conn: sqlite3.Connection, **typed: Any) -> check.Check:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in {**(plugin.config or {}), **typed}.items() if v is not None}
    return check.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def says(found: check.Check) -> tuple[bool, str]:
    (part,) = found.parts
    assert (part.id, part.title) == ("karakeep", "Karakeep")
    return part.ok, part.says


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def test_the_page_has_one_group_a_check_and_titles_without_instructions() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.7.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [{"id": "karakeep", "title": "Karakeep", "settings": ["base_url", "api_key"]}]
    }
    props = m["config_schema"]["properties"]
    assert [props[k]["title"] for k in ("base_url", "api_key")] == ["Address", "API key"]
    assert "Settings › API Keys" in props["api_key"]["description"]
    assert validation.validate_manifest(m) == []


def test_connected_says_as_whom(installed: sqlite3.Connection, karakeep: Karakeep) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert says(found) == (True, "Connected as Mario")
    assert karakeep.asked == [f"GET {BASE}/api/v1/users/me"]
    assert karakeep.timeouts == [6]


def test_a_refused_key_is_a_problem_under_the_key(installed: sqlite3.Connection) -> None:
    found = checked(installed, api_key="ak2_wrong-key-456")
    assert says(found) == (False, "It doesn't take the key")
    assert list(problems(found)) == ["api_key"]
    assert "Settings › API Keys" in problems(found)["api_key"]
    assert "ak2_wrong-key-456" not in found.model_dump_json()


@pytest.mark.parametrize("behaves", ["down", "not-karakeep", "no-route"])
def test_nothing_answering_or_not_karakeep_is_a_problem_under_the_address(
    installed: sqlite3.Connection, karakeep: Karakeep, behaves: str
) -> None:
    karakeep.behaves = behaves
    found = checked(installed)
    assert says(found) == (False, "Nothing answers")
    assert list(problems(found)) == ["base_url"]
    assert "192.168" not in found.model_dump_json() and KEY not in found.model_dump_json()


@pytest.mark.parametrize(("typed", "key"), [({"base_url": None}, "base_url"),
                                             ({"api_key": None}, "api_key")])  # fmt: skip
def test_a_missing_setting_is_a_problem_and_no_call_is_made(
    installed: sqlite3.Connection, karakeep: Karakeep, typed: dict[str, None], key: str
) -> None:
    found = checked(installed, **typed)
    assert not found.ok and list(problems(found)) == [key]
    assert karakeep.asked == []


def test_karakeep_failing_blames_no_setting(
    installed: sqlite3.Connection, karakeep: Karakeep
) -> None:
    karakeep.behaves = "failing"
    found = checked(installed)
    assert says(found) == (False, "It answers with an error: try again in a while")
    assert found.problems == [] and not found.ok


def test_gluos_keeping_it_from_the_network_blames_no_setting(
    installed: sqlite3.Connection, karakeep: Karakeep
) -> None:
    karakeep.behaves = "fenced"
    found = checked(installed)
    assert says(found) == (False, "Gluos keeps it from your network: allow it on this page")
    assert found.problems == []


def test_the_check_saves_nothing_and_never_says_the_key_or_address(
    installed: sqlite3.Connection,
) -> None:
    before = registry.get_plugin(installed, ID)
    found = checked(installed, api_key="ak2_typed-key-789")
    after = registry.get_plugin(installed, ID)
    assert before is not None and after is not None and after.config == before.config
    assert installed.execute("SELECT COUNT(*) FROM plugin_records").fetchone()[0] == 0
    text = found.model_dump_json()
    assert KEY not in text and "ak2_typed" not in text and BASE not in text
