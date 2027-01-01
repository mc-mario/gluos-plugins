"""PST.13: la página de ajustes de Donetick dice si está conectado o qué ajuste falla. El plugin,
la base de datos y el runtime reales, preguntados como los pregunta el servidor (``check.run``).
Solo se finge el borde HTTP (``urllib.request.build_opener``), que responde
``GET /api/v1/chores/`` como dice el docstring del plugin; ningún test abre un socket."""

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
ID = "donetick"
BASE, TOKEN = "http://192.168.10.213:2021", "donetick-secret-token-123"


class Response(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.status = 200

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Donetick:
    """``behaves``: ok | down | slow | not-donetick | no-route | failing | fenced; un token que no
    sea ``TOKEN`` se rechaza con 401, como hace Donetick."""

    def __init__(self) -> None:
        self.behaves = "ok"
        self.chores: list[dict[str, Any]] = [
            {"id": 1, "name": "Regar"},
            {"id": 2, "name": "Barrer"},
        ]
        self.asked: list[str] = []
        self.timeouts: list[float | None] = []

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> Response:
        url = request.full_url
        self.asked.append(f"{request.get_method()} {url.removeprefix(BASE)}")
        self.timeouts.append(timeout)
        if self.behaves == "down":
            raise urllib.error.URLError("connection refused")
        if self.behaves == "slow":
            raise TimeoutError("timed out")
        if self.behaves == "not-donetick":
            return Response(b"<!doctype html><title>Donetick</title>")
        if self.behaves == "no-route":
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), io.BytesIO(b""))
        if self.behaves == "failing":
            raise urllib.error.HTTPError(url, 500, "Oops", Message(), io.BytesIO(b"{}"))
        if self.behaves == "fenced":
            said = Message()
            said["X-Gluos-Refused"] = "192.168.10.213"
            raise urllib.error.HTTPError(url, 403, "Forbidden", said, io.BytesIO(b""))
        if request.get_header("Secretkey") != TOKEN:
            said = json.dumps({"error": "Unauthorized"}).encode()
            raise urllib.error.HTTPError(url, 401, "Unauthorized", Message(), io.BytesIO(said))
        assert url == f"{BASE}/api/v1/chores/", url
        return Response(json.dumps({"res": self.chores}).encode())


@pytest.fixture
def donetick(monkeypatch: pytest.MonkeyPatch) -> Donetick:
    fake = Donetick()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
              donetick: Donetick) -> sqlite3.Connection:  # fmt: skip
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE, "api_token": TOKEN})
    return conn


def checked(conn: sqlite3.Connection, **typed: Any) -> check.Check:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in {**(plugin.config or {}), **typed}.items() if v is not None}
    return check.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def says(found: check.Check) -> tuple[bool, str]:
    (part,) = found.parts
    assert (part.id, part.title) == ("donetick", "Donetick")
    return part.ok, part.says


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def test_the_page_has_two_groups_a_check_and_plain_titles() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.4.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [
            {"id": "donetick", "title": "Donetick", "settings": ["base_url", "api_token"]},
            {"id": "hoy", "title": "Tareas de hoy", "settings": ["timezone"]},
        ]
    }
    props = m["config_schema"]["properties"]
    assert [props[k]["title"] for k in ("base_url", "api_token")] == ["Dirección", "Token de API"]
    assert "Ajustes › API" in props["api_token"]["description"]
    assert props["timezone"]["default"] == "Europe/Madrid"
    assert validation.validate_manifest(m) == []


def test_connected_says_how_many_chores(installed: sqlite3.Connection, donetick: Donetick) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert says(found) == (True, "Conectado · 2 tareas")
    assert donetick.asked == ["GET /api/v1/chores/"] and donetick.timeouts == [6]
    donetick.chores = [{"id": 1, "name": "Regar"}]
    assert says(checked(installed)) == (True, "Conectado · 1 tarea")


def test_a_refused_token_is_a_problem_under_the_token(installed: sqlite3.Connection) -> None:
    found = checked(installed, api_token="donetick-wrong-456")
    assert says(found) == (False, "No acepta el token")
    assert list(problems(found)) == ["api_token"]
    assert "Ajustes › API" in problems(found)["api_token"]
    assert "donetick-wrong-456" not in found.model_dump_json()


@pytest.mark.parametrize("behaves", ["down", "slow", "not-donetick", "no-route"])
def test_nothing_answering_or_not_donetick_is_a_problem_under_the_address(
    installed: sqlite3.Connection, donetick: Donetick, behaves: str
) -> None:
    donetick.behaves = behaves
    found = checked(installed)
    assert says(found) == (False, "No responde")
    assert list(problems(found)) == ["base_url"]
    assert "192.168" not in found.model_dump_json() and TOKEN not in found.model_dump_json()


@pytest.mark.parametrize(("typed", "key"), [({"base_url": None}, "base_url"),
                                             ({"api_token": None}, "api_token")])  # fmt: skip
def test_a_missing_setting_is_a_problem_and_no_call_is_made(
    installed: sqlite3.Connection, donetick: Donetick, typed: dict[str, None], key: str
) -> None:
    found = checked(installed, **typed)
    assert not found.ok and list(problems(found)) == [key]
    assert donetick.asked == []


def test_an_unknown_time_zone_is_a_problem_under_it(installed: sqlite3.Connection) -> None:
    found = checked(installed, timezone="Europe/Atlantis")
    assert says(found) == (True, "Conectado · 2 tareas")
    assert list(problems(found)) == ["timezone"] and not found.ok


def test_donetick_failing_blames_no_setting(
    installed: sqlite3.Connection, donetick: Donetick
) -> None:
    donetick.behaves = "failing"
    found = checked(installed)
    assert says(found) == (False, "Responde con un error: prueba en un rato")
    assert found.problems == [] and not found.ok


def test_gluos_keeping_it_from_the_network_blames_no_setting(
    installed: sqlite3.Connection, donetick: Donetick
) -> None:
    donetick.behaves = "fenced"
    found = checked(installed)
    assert says(found) == (False, "Gluos no le deja llegar a tu red: permítela aquí")
    assert found.problems == []


def test_the_check_saves_nothing_and_never_says_the_token_or_address(
    installed: sqlite3.Connection,
) -> None:
    before = registry.get_plugin(installed, ID)
    found = checked(installed, api_token="donetick-typed-789")
    after = registry.get_plugin(installed, ID)
    assert before is not None and after is not None and after.config == before.config
    assert installed.execute("SELECT COUNT(*) FROM plugin_records").fetchone()[0] == 0
    text = found.model_dump_json()
    assert TOKEN not in text and "donetick-typed" not in text and BASE not in text
