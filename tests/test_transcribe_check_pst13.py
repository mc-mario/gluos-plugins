"""PST.13: Transcribe's settings page checks its remote engine by the service's models list, says
which model the local one uses without a call, and shows each engine's settings only with it.

The repo's real plugin, database and runtime, asked as the server asks them (``check.run``). The
service is faked as ``tests/test_transcribe_plugin.py`` fakes it: a local HTTP server playing an
OpenAI-compatible ``/v1`` (here its ``GET /v1/models``), reached over a real socket.
"""

import json
import sqlite3
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from glueos import validation
from glueos.plugins import check, page, registry
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "transcribe"
KEY = "sk-secret-key-123"
MODELS = {"object": "list", "data": [{"id": "whisper-1", "object": "model"},
                                     {"id": "gpt-4o-transcribe", "object": "model"}]}  # fmt: skip


class Service:
    """An OpenAI-compatible service that wants ``KEY``: each request is kept, ``status`` and
    ``body`` say what ``/v1/models`` answers (``None``: the list), any other path is a 404."""

    def __init__(self) -> None:
        self.status = 200
        self.body: bytes | None = None
        self.headers: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        service = self

        class Endpoint(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the stdlib's name
                service.requests.append({"path": self.path, "auth": self.headers["Authorization"]})
                status, out = service.status, service.body or json.dumps(MODELS).encode()
                if self.path != "/v1/models":
                    status, out = 404, b'{"error": "not found"}'
                elif self.headers["Authorization"] != f"Bearer {KEY}":
                    status, out = 401, b'{"error": {"message": "Incorrect API key"}}'
                self.send_response(status)
                self.send_header("Content-Length", str(len(out)))
                for name, value in service.headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(out)

            def do_POST(self) -> None:  # noqa: N802 - the stdlib's name
                raise AssertionError("the check never sends audio")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib's name
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()


@pytest.fixture
def service() -> Iterator[Service]:
    fake = Service()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def installed(
    conn: sqlite3.Connection, service: Service, monkeypatch: pytest.MonkeyPatch
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"engine": "remote", "remote_url": service.url, "remote_key": KEY})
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


def test_each_engine_s_settings_show_only_with_it_and_the_core_takes_the_page() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.5.0" and m["requires"] == {"gluos": ">=1.9.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    props = m["config_schema"]["properties"]
    assert props["engine"]["enum"] == ["local", "remote"] and "required" not in m["config_schema"]
    assert m["config_page"]["settings"] == {
        "model": {"show_if": {"engine": "local"}},
        "remote_url": {"show_if": {"engine": "remote"}},
        "remote_key": {"show_if": {"engine": "remote"}},
        "remote_model": {"show_if": {"engine": "remote"}},
    }
    assert [(g["id"], g["title"], g["settings"]) for g in m["config_page"]["groups"]] == [
        ("engine", "Engine",
         ["engine", "model", "remote_url", "remote_key", "remote_model", "language"]),
        ("words", "Words", ["words", "corrections"]),
    ]  # fmt: skip
    titles = [props[k]["title"] for k in ("engine", "language", "remote_url", "remote_model")]
    assert titles == ["Engine", "Language", "Service address", "Service model"]
    assert validation.validate_manifest(m) == []
    assert page.manifest_problems(m) == []


def test_the_core_refuses_a_show_if_over_a_value_the_engine_cannot_hold() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    m["config_page"]["settings"]["model"] = {"show_if": {"engine": "cloud"}}
    assert page.manifest_problems(m) != [] and validation.validate_manifest(m) != []


def test_the_remote_engine_answering_with_the_key_is_connected(
    installed: sqlite3.Connection, service: Service
) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert parts(found) == {"engine": (True, "Connected")}
    assert service.requests == [{"path": "/v1/models", "auth": f"Bearer {KEY}"}]


def test_a_full_transcriptions_address_is_asked_at_its_base(
    installed: sqlite3.Connection, service: Service
) -> None:
    assert checked(installed, remote_url=service.url + "/audio/transcriptions/").ok
    assert [r["path"] for r in service.requests] == ["/v1/models"]


def test_the_local_engine_says_its_model_and_makes_no_call(
    installed: sqlite3.Connection, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_call(*args: object, **kwargs: object) -> None:
        raise AssertionError("the local engine's check makes no call")

    monkeypatch.setattr(urllib.request, "urlopen", no_call)
    found = checked(installed, engine="local", model="medium")
    assert found.ok and parts(found) == {
        "engine": (True, "Runs on this server with the medium model")
    }
    assert parts(checked(installed, engine="local")) == {
        "engine": (True, "Runs on this server with the small model")
    }
    assert service.requests == []


def test_a_refused_key_is_a_problem_under_it(
    installed: sqlite3.Connection, service: Service
) -> None:
    found = checked(installed, remote_key="sk-wrong-key")
    assert parts(found) == {"engine": (False, "It does not take the key")}
    assert list(problems(found)) == ["remote_key"]
    assert "sk-wrong-key" not in found.model_dump_json()


def test_a_refusal_of_gluos_itself_is_the_network_permission_not_the_key(
    installed: sqlite3.Connection, service: Service
) -> None:
    service.status, service.body = 403, b"{}"
    service.headers = {"X-Gluos-Refused": "192.168.1.20"}
    found = checked(installed)
    assert parts(found) == {
        "engine": (False, "Gluos keeps it from your network: allow it on this page")
    }
    assert problems(found) == {}


def test_no_key_where_one_is_asked_is_a_problem_under_it(
    installed: sqlite3.Connection, service: Service
) -> None:
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None
    config = {k: v for k, v in (plugin.config or {}).items() if k != "remote_key"}
    found = check.run(installed, plugin, config, plugins_dir=PLUGINS, policy=Policy())
    assert parts(found) == {"engine": (False, "It asks for a key")}
    assert list(problems(found)) == ["remote_key"] and service.requests[0]["auth"] is None


@pytest.mark.parametrize("where", ["nothing", "no-service"])
def test_nothing_answering_at_the_address_is_a_problem_under_it(
    installed: sqlite3.Connection, service: Service, where: str
) -> None:
    if where == "nothing":
        url = "http://127.0.0.1:9/v1"  # the discard port: nothing listens
    else:
        url = service.url.removesuffix("/v1") + "/whisper"
    found = checked(installed, remote_url=url)
    assert list(problems(found)) == ["remote_url"]
    assert "127.0.0.1" not in found.model_dump_json()


def test_a_web_page_at_the_address_is_no_service(
    installed: sqlite3.Connection, service: Service
) -> None:
    service.body = b"<html>a router</html>"
    found = checked(installed)
    assert parts(found) == {"engine": (False, "No service there")}
    assert list(problems(found)) == ["remote_url"]


def test_a_model_the_service_does_not_list_is_under_the_model(
    installed: sqlite3.Connection,
) -> None:
    found = checked(installed, remote_model="whisper-large-v3")
    assert parts(found) == {"engine": (False, "It does not list the model")}
    assert list(problems(found)) == ["remote_model"]


def test_the_service_failing_is_no_setting_s_fault(
    installed: sqlite3.Connection, service: Service
) -> None:
    service.status = 503
    found = checked(installed)
    assert parts(found) == {
        "engine": (False, "The service answers with an error: try again in a while")
    }
    assert found.problems == []


def test_a_missing_address_is_a_problem_with_no_call(
    installed: sqlite3.Connection, service: Service
) -> None:
    found = checked(installed, remote_url=" ")
    assert parts(found) == {"engine": (False, "No service address")}
    assert list(problems(found)) == ["remote_url"] and service.requests == []


def test_the_check_saves_nothing_and_its_answer_holds_no_key(
    installed: sqlite3.Connection,
) -> None:
    def kept() -> list[Any]:
        return [
            [tuple(r) for r in installed.execute(f"SELECT * FROM {t}")]
            for t in ("plugin_records", "attachments", "source_health")
        ]

    before = kept()
    found = checked(installed)
    assert kept() == before and KEY not in found.model_dump_json()
