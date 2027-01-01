"""PST.13: Floppy's settings page says whether it is connected, or which setting is wrong. The
repo's real plugin, database and runtime, asked as the server asks it (``check.run``). Only the
HTTP edge is faked (``urllib.request.urlopen``), answering the completed films as Floppy's
``/api/openapi.yaml`` shapes a ``TrackedMediaEnvelope`` and refusing a token with its
``DetailError``; no test opens a socket."""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from glueos import validation
from glueos.plugins import check, registry
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "floppy"
BASE, TOKEN = "http://192.168.1.20:8000", "floppy-secret-token-123"


class Floppy:
    """``behaves``: ok | down | not-floppy | no-route | failing | fenced; a token other than
    ``TOKEN`` is refused with 401 as Floppy does."""

    def __init__(self) -> None:
        self.behaves = "ok"
        self.total = 214
        self.asked: list[str] = []
        self.timeouts: list[float | None] = []

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> io.BytesIO:
        url = request.full_url
        self.asked.append(f"{request.get_method()} {urlsplit(url).path}")
        self.timeouts.append(timeout)
        if self.behaves == "down":
            raise urllib.error.URLError("connection refused")
        if self.behaves == "not-floppy":
            return io.BytesIO(b"<html>a router</html>")
        if self.behaves == "no-route":
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), io.BytesIO(b""))
        if self.behaves == "failing":
            raise urllib.error.HTTPError(url, 502, "Bad Gateway", Message(), io.BytesIO(b""))
        if self.behaves == "fenced":
            said = Message()
            said["X-Gluos-Refused"] = "192.168.1.20"
            raise urllib.error.HTTPError(url, 403, "Forbidden", said, io.BytesIO(b""))
        if request.get_header("Authorization") != f"Bearer {TOKEN}":
            detail = json.dumps({"detail": "Invalid token"}).encode()
            raise urllib.error.HTTPError(url, 401, "no", Message(), io.BytesIO(detail))
        assert urlsplit(url).path == "/api/v1/media/movie/", url
        asked = parse_qs(urlsplit(url).query)
        assert asked == {"status": ["3"], "limit": ["1"]}
        pagination = {"total": self.total, "limit": 1, "offset": 0, "next": None,
                      "previous": None}  # fmt: skip
        return io.BytesIO(json.dumps({"pagination": pagination, "results": []}).encode())


@pytest.fixture
def floppy(monkeypatch: pytest.MonkeyPatch) -> Floppy:
    fake = Floppy()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
              floppy: Floppy) -> sqlite3.Connection:  # fmt: skip
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE, "token": TOKEN})
    return conn


def checked(conn: sqlite3.Connection, **typed: Any) -> check.Check:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in {**(plugin.config or {}), **typed}.items() if v is not None}
    return check.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def says(found: check.Check) -> tuple[bool, str]:
    (part,) = found.parts
    assert (part.id, part.title) == ("floppy", "Floppy")
    return part.ok, part.says


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def test_the_page_has_one_group_a_check_and_titles_without_instructions() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.11.0" and m["requires"] == {"gluos": ">=1.10.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [{"id": "floppy", "title": "Floppy", "settings": ["base_url", "token"]}]
    }
    props = m["config_schema"]["properties"]
    assert [props[k]["title"] for k in ("base_url", "token")] == ["Address", "API token"]
    assert "Settings › Access & Tokens" in props["token"]["description"]
    assert validation.validate_manifest(m) == []


def test_connected_says_what_floppy_counted(installed: sqlite3.Connection, floppy: Floppy) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert says(found) == (True, "Connected · 214 films watched")
    assert floppy.asked == ["GET /api/v1/media/movie/"] and floppy.timeouts == [6]
    floppy.total = 1
    assert says(checked(installed)) == (True, "Connected · 1 film watched")


def test_a_refused_token_is_a_problem_under_the_token(installed: sqlite3.Connection) -> None:
    found = checked(installed, token="floppy-wrong-token-456")
    assert says(found) == (False, "It doesn't take the token")
    assert list(problems(found)) == ["token"]
    assert "Settings › Access & Tokens" in problems(found)["token"]
    assert "floppy-wrong-token-456" not in found.model_dump_json()


@pytest.mark.parametrize("behaves", ["down", "not-floppy", "no-route"])
def test_nothing_answering_or_not_floppy_is_a_problem_under_the_address(
    installed: sqlite3.Connection, floppy: Floppy, behaves: str
) -> None:
    floppy.behaves = behaves
    found = checked(installed)
    assert says(found) == (False, "Nothing answers")
    assert list(problems(found)) == ["base_url"]
    assert "192.168" not in found.model_dump_json() and TOKEN not in found.model_dump_json()


@pytest.mark.parametrize(("typed", "key"), [({"base_url": None}, "base_url"),
                                             ({"token": None}, "token")])  # fmt: skip
def test_a_missing_setting_is_a_problem_and_no_call_is_made(
    installed: sqlite3.Connection, floppy: Floppy, typed: dict[str, None], key: str
) -> None:
    found = checked(installed, **typed)
    assert not found.ok and list(problems(found)) == [key]
    assert floppy.asked == []


def test_floppy_failing_blames_no_setting(installed: sqlite3.Connection, floppy: Floppy) -> None:
    floppy.behaves = "failing"
    found = checked(installed)
    assert says(found) == (False, "It answers with an error: try again in a while")
    assert found.problems == [] and not found.ok


def test_gluos_keeping_it_from_the_network_blames_no_setting(
    installed: sqlite3.Connection, floppy: Floppy
) -> None:
    floppy.behaves = "fenced"
    found = checked(installed)
    assert says(found) == (False, "Gluos keeps it from your network: allow it on this page")
    assert found.problems == []


def test_the_check_saves_nothing_and_never_says_the_token_or_address(
    installed: sqlite3.Connection,
) -> None:
    before = registry.get_plugin(installed, ID)
    found = checked(installed, token="floppy-typed-token-789")
    after = registry.get_plugin(installed, ID)
    assert before is not None and after is not None and after.config == before.config
    assert installed.execute("SELECT COUNT(*) FROM plugin_records").fetchone()[0] == 0
    text = found.model_dump_json()
    assert TOKEN not in text and "floppy-typed" not in text and BASE not in text
