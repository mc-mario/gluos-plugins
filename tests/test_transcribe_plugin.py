"""PLG.33: plugins/transcribe writes down each voice capture in the background. PLG.77: phrase by
phrase with its times, told the words to expect, correcting what it mishears and learning from the
owner's corrections.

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
        self.replies: list[tuple[int, Any]] = []  # answered first, in order, before status/answer
        self.requests: list[dict[str, Any]] = []
        service = self

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the stdlib's name
                body = self.rfile.read(int(self.headers["Content-Length"]))
                head = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
                form = BytesParser(policy=HTTP).parsebytes(head + body)
                named = [
                    (p.get_param("name", header="content-disposition"), p)
                    for p in form.iter_parts()  # type: ignore[attr-defined]
                ]
                parts = dict(named)
                service.requests.append({
                    "path": self.path,
                    "auth": self.headers["Authorization"],
                    "fields": [(k, p.get_content()) for k, p in named if k != "file"],
                    "filename": parts["file"].get_filename(),
                    "type": parts["file"].get_content_type(),
                    "data": parts["file"].get_payload(decode=True),
                })  # fmt: skip
                status, answer = (
                    service.replies.pop(0) if service.replies else (service.status, service.answer)
                )
                out = json.dumps(answer).encode()
                self.send_response(status)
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


def said(word: str, start: float, end: float) -> types.SimpleNamespace:
    return types.SimpleNamespace(word=word, start=start, end=end)


WHISPERED = [  # faster-whisper's segments, words with their times (word_timestamps=True)
    types.SimpleNamespace(
        start=0.0, end=2.5, text=" call the plumber",
        words=[said(" call", 0.0, 0.4), said(" the", 0.4, 0.6), said(" plumber", 0.6, 2.5)],
    ),
    types.SimpleNamespace(
        start=2.5, end=4.0, text=" tomorrow. Then lunch. ",
        words=[said(" tomorrow.", 2.5, 3.1), said(" Then", 3.3, 3.5), said(" lunch.", 3.5, 4.0)],
    ),
]  # fmt: skip


@pytest.fixture
def whisper(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """A stand-in ``faster_whisper``: logs each model load and transcription."""
    calls: list[tuple[str, Any]] = []

    class WhisperModel:
        def __init__(self, name: str, device: str, compute_type: str) -> None:
            calls.append(("load", (name, device, compute_type)))

        def transcribe(self, audio: Any, language: str | None, **hints: Any) -> tuple[Any, None]:
            calls.append(("transcribe", (audio.read(), language, hints)))
            return iter(WHISPERED), None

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


def phrases(conn: sqlite3.Connection, object_id: str) -> list[dict[str, Any]] | None:
    q = "SELECT transcript_segments FROM attachments WHERE object_id = ?"
    raw = conn.execute(q, (object_id,)).fetchone()[0]
    return None if raw is None else json.loads(raw)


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
    assert sent["fields"] == [
        ("model", "whisper-1"),
        ("language", "es"),
        ("response_format", "verbose_json"),
        ("timestamp_granularities[]", "segment"),
        ("timestamp_granularities[]", "word"),
    ]
    assert phrases(conn, object_id) is None  # an answer of a text alone keeps no phrases
    assert (sent["filename"], sent["type"], sent["data"]) == ("audio.ogg", "audio/ogg", VOICE)


async def test_the_local_engine_loads_its_model_once(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    whisper: list[tuple[str, Any]],
) -> None:
    plugin(model="base")

    first, second = await capture(client), await capture(client, b"RIFF wav", "audio/wav")

    said = "call the plumber tomorrow. Then lunch."
    assert transcript(conn, first) == transcript(conn, second) == said
    assert phrases(conn, first) == [
        {"start": 0.0, "end": 3.1, "text": "call the plumber tomorrow."},
        {"start": 3.3, "end": 4.0, "text": "Then lunch."},
    ]
    assert whisper == [
        ("load", ("base", "cpu", "int8")),
        ("transcribe", (VOICE, None, {"word_timestamps": True})),
        ("transcribe", (b"RIFF wav", None, {"word_timestamps": True})),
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


def fields(request: dict[str, Any]) -> dict[str, str]:
    return {k: v for k, v in request["fields"] if k != "timestamp_granularities[]"}


VERBOSE = {  # Whisper's verbose_json, with both granularities
    "task": "transcribe", "language": "english", "duration": 5.0,
    "text": " Buy saffron. For the risotto? ",
    "segments": [{"id": 0, "start": 0.0, "end": 5.0, "text": " Buy saffron. For the risotto? "}],
    "words": [
        {"word": "Buy", "start": 0.2, "end": 0.5}, {"word": "saffron.", "start": 0.5, "end": 1.4},
        {"word": "For", "start": 2.0, "end": 2.2}, {"word": "the", "start": 2.2, "end": 2.3},
        {"word": "risotto?", "start": 2.3, "end": 3.0},
    ],
}  # fmt: skip


async def test_the_remote_engine_keeps_each_sentence_with_its_times(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url)
    service.answer = VERBOSE

    object_id = await capture(client)

    assert transcript(conn, object_id) == "Buy saffron. For the risotto?"
    assert phrases(conn, object_id) == [
        {"start": 0.2, "end": 1.4, "text": "Buy saffron."},
        {"start": 2.0, "end": 3.0, "text": "For the risotto?"},
    ]
    assert len(service.requests) == 1


async def test_a_service_that_refuses_verbose_json_is_asked_for_plain_json(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url)
    refused = {"error": {"message": "response_format 'verbose_json' is not supported"}}
    service.replies = [(400, refused)]

    object_id = await capture(client)

    assert transcript(conn, object_id) == "buy saffron for the risotto"
    assert phrases(conn, object_id) is None and last_error(conn) is None
    first, second = service.requests
    assert fields(first)["response_format"] == "verbose_json"
    assert second["fields"] == [("model", "whisper-1"), ("response_format", "json")]

    service.replies = [(422, refused), (400, {"error": {"message": "bad audio"}})]
    await capture(client)  # the plain request is refused too: that is the failure
    assert last_error(conn) == "for the owner: the speech-to-text service answered 400"
    assert len(service.requests) == 4


async def test_segments_without_word_times_are_kept_as_the_service_cut_them(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url)
    service.answer = {
        "text": "Buy saffron for the risotto. And rice.",
        "segments": [
            {"id": 0, "start": 0.0, "end": 2.0, "text": " Buy saffron for the risotto."},
            {"id": 1, "start": 2.0, "end": 3.5, "text": " And  rice."},
        ],
        "words": [{"word": "Buy"}, {"word": "saffron"}],  # no times
    }

    object_id = await capture(client)

    assert phrases(conn, object_id) == [
        {"start": 0.0, "end": 2.0, "text": "Buy saffron for the risotto."},
        {"start": 2.0, "end": 3.5, "text": "And rice."},
    ]
    service.answer = {"text": "Buy saffron.", "segments": [{"start": 3.0, "end": 1.0, "text": "x"}]}
    later = await capture(client)  # times the core cannot keep: the text alone
    assert transcript(conn, later) == "Buy saffron." and phrases(conn, later) is None


async def test_a_parakeet_answer_in_17_second_chunks_is_cut_into_sentences(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url, remote_model="parakeet", language="es")
    text = [
        ("Hemos", 0.3), ("instalado", 0.7), ("el", 1.4), ("Paraqued.", 1.6), ("Ahora", 3.0),
        ("pruebo", 3.4), ("la", 3.9), ("puntuación", 4.1), ("y", 12.0), ("sigue", 12.3),
        ("igual,", 12.8), ("¿verdad?", 16.2), ("Pongo", 17.4), ("un", 17.9), ("ocho", 18.1),
    ]  # fmt: skip
    words = [{"word": w, "start": t, "end": round(t + 0.35, 2)} for w, t in text]
    service.answer = {  # parakeet-asr's verbose_json: Whisper's shape, segments of decoding chunks
        "task": "transcribe", "language": "es", "duration": 18.6,
        "text": " ".join(w for w, _ in text),
        "segments": [
            {"id": 0, "start": 0.0, "end": 17.0, "text": " ".join(w for w, _ in text[:12])},
            {"id": 1, "start": 17.0, "end": 18.6, "text": " ".join(w for w, _ in text[12:])},
        ],
        "words": words,
    }  # fmt: skip

    object_id = await capture(client)

    assert phrases(conn, object_id) == [
        {"start": 0.3, "end": 1.95, "text": "Hemos instalado el Paraqued."},
        {"start": 3.0, "end": 16.55, "text": "Ahora pruebo la puntuación y sigue igual, ¿verdad?"},
        {"start": 17.4, "end": 18.45, "text": "Pongo un ocho"},
    ]
    assert transcript(conn, object_id) == " ".join(w for w, _ in text)


async def test_words_go_to_the_engines_and_corrections_fix_the_text_and_every_phrase(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
    whisper: list[tuple[str, Any]],
) -> None:
    corrections = [
        {"from": "plumber", "to": "Mario"},
        {"from": "then lunch", "to": "then Land Israel"},
        {"from": "the", "to": "THE"},  # a whole word: not inside 'Then'
    ]
    plugin(words=["Parakeet", "Land Israel"], corrections=corrections)

    local = await capture(client)

    hints = {"hotwords": "Parakeet, Land Israel", "initial_prompt": "Parakeet, Land Israel"}
    assert whisper[-1] == ("transcribe", (VOICE, None, {"word_timestamps": True, **hints}))
    assert transcript(conn, local) == "call THE Mario tomorrow. then Land Israel."
    assert [p["text"] for p in phrases(conn, local) or []] == [
        "call THE Mario tomorrow.",
        "then Land Israel.",
    ]

    plugin(
        engine="remote",
        remote_url=service.url,
        words=["Parakeet"],
        corrections=[{"from": "Paraqued", "to": "Parakeet"}],
    )
    service.answer = {"text": "el paraqued, Paraqueds y PARAQUED."}  # a text alone: fixed too
    remote = await capture(client)

    assert fields(service.requests[-1])["prompt"] == "Parakeet"
    assert transcript(conn, remote) == "el Parakeet, Paraqueds y Parakeet."


async def attachment_of(client: httpx.AsyncClient, object_id: str) -> str:
    (attachment,) = (await client.get(f"/api/v1/objects/{object_id}/attachments")).json()
    return attachment["id"]


async def settings(client: httpx.AsyncClient) -> dict[str, Any]:
    return (await client.get(f"/api/v1/plugins/{ID}/config")).json()


async def test_a_correction_with_add_goes_into_the_settings_and_never_redoes_a_recording(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    owners = {"from": "glu os", "to": "Gluos"}
    plugin(engine="remote", remote_url=service.url, words=["Gluos"], corrections=[owners])
    service.answer = {"text": "Hemos instalado el Parakit. Pongo un ocho."}
    before = await capture(client)
    attachment = await attachment_of(client, before)
    saved = await settings(client)

    resp = await client.put(
        f"/api/v1/attachments/{attachment}/transcript",
        json={"texts": ["Hemos instalado el Parakeet. Pongo un ocho."]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["replaced"] == [{"from": "Parakit", "to": "Parakeet"}]
    assert await settings(client) == saved  # learn false: nothing changes

    url = f"/api/v1/attachments/{attachment}/transcript/learn"
    for wrong in ("Parakit", "parakit"):
        replaced = [{"from": wrong, "to": "Parakeet"}]
        assert (await client.post(url, json={"replaced": replaced})).status_code == 204
    later = [{"from": "Paraquit", "to": "parakeet"}, {"from": "Parakit", "to": "Parakeet AI"}]
    assert (await client.post(url, json={"replaced": later})).status_code == 204

    now = await settings(client)
    assert now["words"] == ["Gluos", "Parakeet", "Parakeet AI"]  # each once, case aside
    assert now["corrections"] == [
        owners,  # the owner's own row, left as it was
        {"from": "Paraquit", "to": "parakeet"},
        {"from": "Parakit", "to": "Parakeet AI"},  # the later pair for Parakit
    ]
    assert transcript(conn, before) == "Hemos instalado el Parakeet. Pongo un ocho."  # not redone
    assert runs(conn).count(("ok", "on_transcript_corrected")) == 4
    requests = len(service.requests)

    service.answer = {"text": "Probando Parakit y paraquit con glu os."}
    after = await capture(client)

    assert len(service.requests) == requests + 1  # only the new recording
    assert fields(service.requests[-1])["prompt"] == "Gluos, Parakeet, Parakeet AI"
    assert transcript(conn, after) == "Probando Parakeet AI y parakeet con Gluos."
    assert transcript(conn, before) == "Hemos instalado el Parakeet. Pongo un ocho."

    plugin(engine="remote", remote_url=service.url, words=["Gluos"])  # removed on the page
    service.answer = {"text": "Parakit"}
    assert transcript(conn, await capture(client)) == "Parakit"
    assert fields(service.requests[-1])["prompt"] == "Gluos"


async def transcription(client: httpx.AsyncClient, object_id: str) -> dict[str, Any] | None:
    (row,) = (await client.get(f"/api/v1/objects/{object_id}/attachments")).json()
    return (row.get("meta") or {}).get("transcription")


async def test_a_recording_it_cannot_transcribe_is_failed_and_try_again_asks_again(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    service: Service,
) -> None:
    plugin(engine="remote", remote_url=service.url, remote_key=KEY)
    service.status, service.answer = 503, {}

    object_id = await capture(client)

    failed = await transcription(client, object_id)
    assert failed is not None and (failed["state"], failed["by"]) == ("failed", ID)
    assert runs(conn) == [("error", "on_ingest")]
    service.status, service.answer = 200, {"text": " buy saffron "}
    attachment_id = await attachment_of(client, object_id)
    retried = await client.post(f"/api/v1/attachments/{attachment_id}/transcript/retry")
    assert retried.status_code == 202, retried.text
    assert transcript(conn, object_id) == "buy saffron"
    assert await transcription(client, object_id) is None
    assert runs(conn) == [("error", "on_ingest"), ("ok", "on_ingest")]


async def test_a_missing_engine_fails_the_recording_too(
    plugin: Callable[..., None], client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    plugin()

    object_id = await capture(client)

    assert ((await transcription(client, object_id)) or {}).get("state") == "failed"


async def test_a_queued_recording_says_nothing_and_its_transcript_leaves_no_state(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    whisper: list[tuple[str, Any]],
    queue: None,
) -> None:
    plugin()
    object_id = await capture(client)
    assert await transcription(client, object_id) is None  # not started: nothing said yet

    await drain()

    assert transcript(conn, object_id) == "call the plumber tomorrow. Then lunch."
    assert await transcription(client, object_id) is None


# --- PST.9: the local model is a choice ---


def test_the_local_model_is_a_choice_of_the_five_local_models(
    plugin: Callable[..., None],
) -> None:
    schema = json.loads((PLUGINS / ID / "plugin.json").read_text())["config_schema"]
    model = schema["properties"]["model"]
    assert model == {
        "title": "Local model",
        "type": "string",
        "enum": ["tiny", "base", "small", "medium", "large-v3"],
        "default": "small",
    }
    plugin(model="large-v3")
    with pytest.raises(Exception, match="config"):
        plugin(model="large-v2")


async def test_a_model_saved_outside_the_choices_keeps_transcribing_and_says_why_nothing_is_learned(
    conn: sqlite3.Connection,
    plugin: Callable[..., None],
    client: httpx.AsyncClient,
    whisper: list[tuple[str, Any]],
) -> None:
    plugin()
    registry.set_config(conn, ID, {"model": "distil-large-v3"})  # as 0.3.1 could save it

    note = await capture(client)

    assert transcript(conn, note) == "call the plumber tomorrow. Then lunch."
    assert whisper[0] == ("load", ("distil-large-v3", "cpu", "int8"))

    url = f"/api/v1/attachments/{await attachment_of(client, note)}/transcript/learn"
    replaced = [{"from": "plumber", "to": "Plummer"}]
    await client.post(url, json={"replaced": replaced})
    assert runs(conn)[-1] == ("error", "on_transcript_corrected")
    assert "'distil-large-v3' is not one of the Transcribe plugin's choices" in (
        last_error(conn) or ""
    )
    assert await settings(client) == {"model": "distil-large-v3"}  # kept as saved
