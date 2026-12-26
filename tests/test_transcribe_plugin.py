"""PLG.33: plugins/transcribe writes down each voice capture in the background.

The repo's real plugin, database, ingest endpoint, runtime and Huey. Only the engine is faked: the
local one as a stand-in ``faster_whisper`` module, the remote one as a local HTTP server playing an
OpenAI-compatible ``/v1/audio/transcriptions`` endpoint (the plugin's real multipart request
reaches it over a socket).
"""

import asyncio
import json
import sqlite3
import sys
import threading
import types
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos.plugins import registry
from glueos.search import fts_search
from glueos.tasks import huey

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "transcribe"
VOICE = b"OggS fake opus bytes"
KEY = "sk-secret-key-123"


@pytest.fixture(autouse=True)
def blob_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLUEOS_BLOBS", str(tmp_path / "blobs"))


@pytest.fixture
def plugin(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> Callable[..., object]:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    return lambda **config: registry.enable(conn, ID, config)


class Service:
    """A fake speech-to-text service: records each request, answers with ``status``/``answer``."""

    def __init__(self) -> None:
        self.status = 200
        self.answer: Any = {"text": " buy saffron for the risotto "}
        self.requests: list[dict[str, Any]] = []
        service = self

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the stdlib's name
                body = self.rfile.read(int(self.headers["Content-Length"]))
                head = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
                form = BytesParser(policy=HTTP).parsebytes(head + body)
                parts = {
                    p.get_param("name", header="content-disposition"): p
                    for p in form.iter_parts()  # type: ignore[attr-defined]
                }
                service.requests.append({
                    "path": self.path,
                    "auth": self.headers["Authorization"],
                    "fields": {k: p.get_content() for k, p in parts.items() if k != "file"},
                    "filename": parts["file"].get_filename(),
                    "type": parts["file"].get_content_type(),
                    "data": parts["file"].get_payload(decode=True),
                })  # fmt: skip
                out = json.dumps(service.answer).encode()
                self.send_response(service.status)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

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
def whisper(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """A stand-in ``faster_whisper``: logs each model load and transcription."""
    calls: list[tuple[str, Any]] = []

    class WhisperModel:
        def __init__(self, name: str, device: str, compute_type: str) -> None:
            calls.append(("load", (name, device, compute_type)))

        def transcribe(self, audio: Any, language: str | None) -> tuple[Any, None]:
            calls.append(("transcribe", (audio.read(), language)))
            segment = types.SimpleNamespace
            return iter([segment(text=" call the plumber"), segment(text=" tomorrow. ")]), None

    module = types.ModuleType("faster_whisper")
    setattr(module, "WhisperModel", WhisperModel)  # noqa: B010 - a module built at run time
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    return calls


@pytest.fixture
def queue() -> Iterator[None]:
    """A real, non-inline queue the test drains by hand, as a worker would."""
    huey.immediate = False
    huey.flush()
    yield
    huey.flush()
    huey.immediate = True


async def drain() -> None:
    def _drain() -> None:
        later = datetime.now() + timedelta(seconds=60)
        while queued := ([t] if (t := huey.dequeue()) else huey.read_schedule(later)):
            for task in queued:
                huey.execute(task, timestamp=later)

    await asyncio.to_thread(_drain)


async def capture(client: httpx.AsyncClient, data: bytes = VOICE, mime: str = "audio/ogg") -> str:
    resp = await client.post("/api/v1/ingest", files={"file": ("voice", data, mime)})
    assert resp.status_code == 201, resp.text
    return resp.json()["object"]["id"]


def transcript(conn: sqlite3.Connection, object_id: str) -> str | None:
    q = "SELECT transcript_text FROM attachments WHERE object_id = ?"
    return conn.execute(q, (object_id,)).fetchone()[0]


def runs(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    q = "SELECT status, trigger FROM runs WHERE plugin_id = ? ORDER BY started_at"
    return [tuple(r) for r in conn.execute(q, (ID,))]


def last_error(conn: sqlite3.Connection) -> str | None:
    q = "SELECT last_error FROM source_health WHERE plugin_id = ?"
    return conn.execute(q, (ID,)).fetchone()[0]


def test_it_ships_disabled_and_validates_its_config(
    conn: sqlite3.Connection, plugin: Callable[..., None]
) -> None:
    assert len(registry.spaces_on(conn, ID)) == 0
    with pytest.raises(Exception, match="config"):
        plugin(engine="cloud")


async def test_the_remote_engine_runs_after_the_capture_not_during_it(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
    queue: None,
) -> None:
    plugin(engine="remote", remote_url=service.url, remote_key=KEY, language="es")

    object_id = await capture(client)
    assert transcript(conn, object_id) is None and runs(conn) == []  # the request only enqueued
    assert service.requests == []
    await drain()

    assert transcript(conn, object_id) == "buy saffron for the risotto"
    assert fts_search(conn, "saffron") == [object_id]
    assert runs(conn) == [("ok", "on_ingest")] and last_error(conn) is None
    (sent,) = service.requests
    assert sent["path"] == "/v1/audio/transcriptions" and sent["auth"] == f"Bearer {KEY}"
    assert sent["fields"] == {"model": "whisper-1", "response_format": "json", "language": "es"}
    assert (sent["filename"], sent["type"], sent["data"]) == ("audio.ogg", "audio/ogg", VOICE)


async def test_the_local_engine_loads_its_model_once(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    whisper: list[tuple[str, Any]],
) -> None:
    plugin(model="base")

    first, second = await capture(client), await capture(client, b"RIFF wav", "audio/wav")

    assert transcript(conn, first) == transcript(conn, second) == "call the plumber tomorrow."
    assert whisper == [
        ("load", ("base", "cpu", "int8")),
        ("transcribe", (VOICE, None)),
        ("transcribe", (b"RIFF wav", None)),
    ]
    assert fts_search(conn, "plumber") == [first, second]


async def test_a_missing_engine_says_so_in_plain_words(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "faster_whisper", None)  # not installed: import fails
    plugin()

    object_id = await capture(client)  # the capture is kept all the same

    assert transcript(conn, object_id) is None
    assert runs(conn) == [("error", "on_ingest")]
    assert last_error(conn) == (
        "for the owner: the local engine is not installed: install faster-whisper on the server"
        " (uv sync --extra transcribe, or build the image with EXTRAS=transcribe),"
        " or set the engine to remote"
    )
    listed = {p["id"]: p for p in (await client.get("/api/v1/plugins")).json()}
    assert listed[ID]["health"]["state"] == "failed"
    assert listed[ID]["health"]["message"] == (  # the plugin's page shows why (#525)
        "the local engine is not installed: install faster-whisper on the server"
        " (uv sync --extra transcribe, or build the image with EXTRAS=transcribe),"
        " or set the engine to remote"
    )
    plugin(engine="remote")
    await capture(client)
    assert (last_error(conn) or "").startswith("for the owner: the remote engine has no service")


async def test_a_failing_service_is_reported_without_its_key(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url + "/", remote_key=KEY)
    service.status, service.answer = 401, {"error": {"message": f"bad key {KEY}"}}

    object_id = await capture(client)

    assert transcript(conn, object_id) is None
    assert last_error(conn) == (
        "for the owner: the speech-to-text service answered 401 (is the key right?)"
    )
    listed = (await client.get("/api/v1/plugins")).text
    assert "is the key right?" in listed and KEY not in listed and service.url not in listed
    service.status, service.answer = 200, {"segments": []}
    await capture(client)
    assert last_error(conn) == (
        "for the owner: the speech-to-text service sent an answer without a text"
    )


async def test_text_and_photo_captures_are_left_alone(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url)

    resp = await client.post("/api/v1/ingest", json={"text": "just words"})
    assert resp.status_code == 201
    await capture(client, b"\x89PNG\r\n\x1a\n" + bytes(32), "image/png")

    assert runs(conn) == [] and service.requests == []
