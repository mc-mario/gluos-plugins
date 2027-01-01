"""PST.13: la página de ajustes de Tandoor dice si está conectado o qué ajuste falla. El plugin,
la base de datos y el runtime reales, preguntados como los pregunta el servidor (``check.run``).
Solo se finge el borde HTTP (``urllib.request.build_opener``), que responde ``GET /api/recipe/``
como la API REST de Django de Tandoor (``{count, results}``, y ``{"detail"}`` a un token que no
vale); ningún test abre un socket."""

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
ID = "tandoor"
BASE, TOKEN = "http://192.168.1.20:8080", "tandoor-secret-token-123"


class Response(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.status = 200

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def refused(url: str, code: int, body: bytes, said: Message | None = None) -> Exception:
    return urllib.error.HTTPError(url, code, "No", said or Message(), io.BytesIO(body))


class Tandoor:
    """``behaves``: ok | down | slow | not-tandoor | no-route | moved | failing | proxy | fenced;
    un token que no sea ``TOKEN`` se rechaza con 401 y ``{"detail"}``, en cada cabecera."""

    def __init__(self) -> None:
        self.behaves = "ok"
        self.count = 214
        self.asked: list[str] = []
        self.timeouts: list[float | None] = []

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> Response:
        url = request.full_url
        self.asked.append(f"{request.get_method()} {urlsplit(url).path}")
        self.timeouts.append(timeout)
        if self.behaves == "down":
            raise urllib.error.URLError("connection refused")
        if self.behaves == "slow":
            raise TimeoutError("timed out")
        if self.behaves == "not-tandoor":
            return Response(b"<html>a router</html>")
        if self.behaves == "no-route":
            raise refused(url, 404, b"<html>Not found</html>")
        if self.behaves == "moved":
            raise refused(url, 301, b"")
        if self.behaves == "failing":
            raise refused(url, 500, b"<html>Server Error</html>")
        if self.behaves == "proxy":
            raise refused(url, 403, b"error code: 1010")
        if self.behaves == "fenced":
            said = Message()
            said["X-Gluos-Refused"] = "192.168.1.20"
            raise refused(url, 403, b"", said)
        if request.get_header("Authorization") != f"Token {TOKEN}":
            raise refused(url, 401, json.dumps({"detail": "Invalid token."}).encode())
        assert urlsplit(url).path == "/api/recipe/" and parse_qs(urlsplit(url).query) == {
            "page_size": ["1"]
        }, url
        page = {"count": self.count, "next": None, "previous": None, "results": []}
        return Response(json.dumps(page).encode())


@pytest.fixture
def tandoor(monkeypatch: pytest.MonkeyPatch) -> Tandoor:
    fake = Tandoor()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
              tandoor: Tandoor) -> sqlite3.Connection:  # fmt: skip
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
    assert (part.id, part.title) == ("tandoor", "Tandoor")
    return part.ok, part.says


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def test_the_page_has_one_group_a_check_and_plain_titles() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.8.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [{"id": "tandoor", "title": "Tandoor", "settings": ["base_url", "api_token"]}]
    }
    props = m["config_schema"]["properties"]
    assert [props[k]["title"] for k in ("base_url", "api_token")] == ["Dirección", "Token de API"]
    assert validation.validate_manifest(m) == []


def test_connected_says_how_many_recipes(installed: sqlite3.Connection, tandoor: Tandoor) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert says(found) == (True, "Conectado · 214 recetas")
    assert tandoor.asked == ["GET /api/recipe/"] and tandoor.timeouts == [6]
    tandoor.count = 1
    assert says(checked(installed)) == (True, "Conectado · 1 receta")
    assert says(checked(installed, api_token=f"Token {TOKEN}")) == (True, "Conectado · 1 receta")


def test_a_refused_token_is_a_problem_under_the_token(
    installed: sqlite3.Connection, tandoor: Tandoor
) -> None:
    found = checked(installed, api_token="tandoor-wrong-456")
    assert says(found) == (False, "No acepta el token")
    assert list(problems(found)) == ["api_token"]
    assert "Restablecer token de API" in problems(found)["api_token"]
    assert "tandoor-wrong-456" not in found.model_dump_json()
    assert len(tandoor.asked) == 3  # Token, Bearer and X-Session-Token, each refused
    assert set(tandoor.timeouts) == {6}


@pytest.mark.parametrize("behaves", ["down", "slow", "not-tandoor", "no-route"])
def test_nothing_answering_or_not_tandoor_is_a_problem_under_the_address(
    installed: sqlite3.Connection, tandoor: Tandoor, behaves: str
) -> None:
    tandoor.behaves = behaves
    found = checked(installed)
    assert says(found) == (False, "No responde")
    assert list(problems(found)) == ["base_url"]
    assert "192.168" not in found.model_dump_json() and TOKEN not in found.model_dump_json()


def test_an_address_that_sends_elsewhere_is_a_problem_under_it(
    installed: sqlite3.Connection, tandoor: Tandoor
) -> None:
    tandoor.behaves = "moved"
    found = checked(installed)
    assert says(found) == (False, "Manda a otra dirección")
    assert list(problems(found)) == ["base_url"]


@pytest.mark.parametrize(("typed", "key"), [({"base_url": None}, "base_url"),
                                             ({"api_token": None}, "api_token")])  # fmt: skip
def test_a_missing_setting_is_a_problem_and_no_call_is_made(
    installed: sqlite3.Connection, tandoor: Tandoor, typed: dict[str, Any], key: str
) -> None:
    found = checked(installed, **typed)
    assert not found.ok and list(problems(found)) == [key]
    assert tandoor.asked == []


@pytest.mark.parametrize(
    ("behaves", "said"),
    [
        ("failing", "Responde con un error: prueba en un rato"),
        ("proxy", "Algo por delante de Tandoor bloquea la petición"),
        ("fenced", "Gluos no le deja llegar a tu red: permítela aquí"),
    ],
)
def test_what_is_no_settings_fault_blames_none(
    installed: sqlite3.Connection, tandoor: Tandoor, behaves: str, said: str
) -> None:
    tandoor.behaves = behaves
    found = checked(installed)
    assert says(found) == (False, said)
    assert found.problems == [] and not found.ok


def test_the_check_saves_nothing_and_never_says_the_token_or_address(
    installed: sqlite3.Connection,
) -> None:
    before = registry.get_plugin(installed, ID)
    found = checked(installed, api_token="tandoor-typed-789")
    after = registry.get_plugin(installed, ID)
    assert before is not None and after is not None and after.config == before.config
    assert installed.execute("SELECT COUNT(*) FROM plugin_records").fetchone()[0] == 0
    text = found.model_dump_json()
    assert TOKEN not in text and "tandoor-typed" not in text and BASE not in text
