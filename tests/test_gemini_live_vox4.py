"""VOX.4: plugins/gemini-live provides the voice, run through the relay against a fake Gemini Live.

The repo's real plugin, relay, runtime and database. Only the outbound network is faked:
``websockets.asyncio.client.connect`` dials a WebSocket server in this test standing in for
Gemini Live's ``BidiGenerateContent``, after recording the address and headers the plugin used.
"""

import asyncio
import base64
import io
import json
import re
import shutil
import sqlite3
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets.asyncio.client
import websockets.asyncio.server
from websockets.asyncio.server import ServerConnection
from websockets.http11 import Request, Response

from glueos import db
from glueos.app import app
from glueos.domain import voice, voice_tools
from glueos.validation import validate_manifest
from tests.conftest import AsyncWebSocket, connect_ws

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "gemini-live"
KEY = "AIza-test-key-never-shown"
START = {"type": "start", "space": None, "conversation": None, "client": "web"}
SAME_SITE = {"Host": "test", "Origin": "http://test"}
PCM_IN = bytes(range(256)) * 4  # 16 kHz from the owner
PCM_OUT = bytes(reversed(range(256))) * 6  # 24 kHz from Gemini
ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

Make = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


class Line:
    """One connection the plugin opened to the fake Gemini."""

    def __init__(self, ws: ServerConnection) -> None:
        self.ws = ws
        self.setup: dict[str, Any] = {}

    async def receive(self) -> dict[str, Any]:
        return json.loads(await asyncio.wait_for(self.ws.recv(), 5))

    async def start(self) -> dict[str, Any]:
        """Read the setup and answer setupComplete."""
        self.setup = (await self.receive())["setup"]
        await self.send({"setupComplete": {}})
        return self.setup

    async def until(self, key: str) -> dict[str, Any]:
        """The next message carrying ``key`` (realtimeInput, toolResponse, ...)."""
        while True:
            message = await self.receive()
            if key in message:
                return message[key]

    async def send(self, message: dict[str, Any]) -> None:
        await self.ws.send(json.dumps(message).encode())  # Gemini sends binary frames

    async def hold(self) -> None:
        """Keep the line open until the plugin closes it."""
        await self.ws.wait_closed()


Script = Callable[[Line, int], Awaitable[None]]


class Gemini:
    """The fake Gemini Live: ``script(line, n)`` plays the n-th connection (from 0)."""

    def __init__(self) -> None:
        self.dialed: list[tuple[str, dict[str, str]]] = []
        self.lines: list[Line] = []
        self.script: Script = lambda line, n: line.hold()
        self.status: HTTPStatus | None = None  # answer the handshake with this instead
        self.url = ""

    async def serve(self, ws: ServerConnection) -> None:
        line = Line(ws)
        self.lines.append(line)
        with suppress(websockets.exceptions.ConnectionClosed):
            await self.script(line, len(self.lines) - 1)

    def handshake(self, ws: ServerConnection, request: Request) -> Response | None:
        assert request.headers["x-goog-api-key"] == KEY
        return None if self.status is None else ws.respond(self.status, "no\n")


@pytest.fixture
async def gemini(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Gemini]:
    fake = Gemini()
    async with websockets.asyncio.server.serve(
        fake.serve, "127.0.0.1", 0, process_request=fake.handshake
    ) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        fake.url = f"ws://127.0.0.1:{port}/"
        real = websockets.asyncio.client.connect

        def dial(uri: str, **kwargs: Any) -> Any:
            fake.dialed.append((uri, dict(kwargs.get("additional_headers") or {})))
            return real(fake.url, **kwargs)

        monkeypatch.setattr(websockets.asyncio.client, "connect", dial)
        yield fake


@pytest.fixture
async def calls(
    make_client: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """A client whose app has gemini-live, on with a key; the check that enable runs reads the
    model from a fake of Gemini's REST API (``urllib.request.urlopen``)."""
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: io.BytesIO(
        json.dumps({"name": "models/gemini-live-1",
                    "supportedGenerationMethods": ["bidiGenerateContent"]}).encode()
    ))  # fmt: skip
    folder = tmp_path / "bundled"
    shutil.copytree(PLUGIN, folder / "gemini-live")
    async with make_client(GLUEOS_PLUGINS_DIR=str(folder)) as c:
        on = await c.post(
            "/api/v1/plugins/gemini-live/enable", json={"config": {"api_key": KEY}},
            headers=SAME_SITE,
        )  # fmt: skip
        assert on.status_code == 200 and on.json()["check"]["ok"] is True, on.text
        yield c


async def _start(ws: AsyncWebSocket) -> dict[str, Any]:
    await ws.send_json(START)
    ready = json.loads(str(await ws.receive()))
    assert ready["type"] == "ready" and ready["provider"]["id"] == "gemini-live"
    return ready


async def _until(ws: AsyncWebSocket, done: Callable[[Any], bool]) -> list[Any]:
    """Every message up to and including the first that is ``done`` (JSON frames parsed)."""
    got: list[Any] = []
    while True:
        message = await ws.receive()
        got.append(json.loads(message) if isinstance(message, str) else message)
        if done(got[-1]):
            return got


def _is(kind: str, **fields: Any) -> Callable[[Any], bool]:
    return lambda f: isinstance(f, dict) and f["type"] == kind and fields.items() <= f.items()


async def _hang_up(ws: AsyncWebSocket) -> list[Any]:
    await ws.send_json({"type": "end"})
    return await _until(ws, _is("ended"))


def _run(db_path: Path, conversation: str) -> sqlite3.Row:
    conn = db.connect(db_path)
    try:
        return conn.execute(
            'SELECT * FROM runs WHERE "trigger" = ?', (f"voice:{conversation}",)
        ).fetchone()
    finally:
        conn.close()


async def _ended_run(db_path: Path, conversation: str) -> sqlite3.Row:
    for _ in range(250):
        row = _run(db_path, conversation)
        if row is not None and row["status"] != "running":
            return row
        await asyncio.sleep(0.02)
    raise AssertionError("the call's run did not end")


def _texts(note: dict[str, Any]) -> list[str]:
    return [b["text"] for b in note["blocks"]["blocks"]]


def _content(**fields: Any) -> dict[str, Any]:
    return {"serverContent": fields}


def _audio(pcm: bytes) -> dict[str, Any]:
    data = base64.b64encode(pcm).decode()
    return _content(modelTurn={"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                                          "data": data}}]})  # fmt: skip


def _tool(
    name: str, blocking: bool, run: Callable[[voice.Call, dict[str, Any], str], dict[str, Any]]
) -> voice_tools.Tool:
    return voice_tools.Tool(
        name=name, description=f"The {name} tool.",
        parameters={"type": "object", "properties": {"n": {"type": "integer"}}},
        blocking=blocking, label=f"Ran {name}", run=run,
    )  # fmt: skip


# --- the manifest ---


def test_the_manifest_is_valid_ships_off_and_pins_its_model() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert validate_manifest(manifest) == []
    assert manifest["triggers"] == [{"type": "voice"}, {"type": "check"}]
    props = manifest["config_schema"]["properties"]
    assert props["api_key"]["writeOnly"] is True
    assert props["model"]["default"] == "gemini-live-1"  # pinned (ai.google.dev, Live API)
    assert {"api_key", "model", "api_version", "voice", "language"} == set(props)
    from jsonschema import Draft202012Validator

    schema = Draft202012Validator(manifest["config_schema"])
    assert schema.is_valid({"api_key": "k", "model": "gemini-4-live"})
    assert not schema.is_valid({"api_key": "k", "model": "gemini-live-latest"})
    assert schema.is_valid({"api_key": "k", "language": "es-ES"})
    assert not schema.is_valid({"api_key": "k", "language": "Spanish"})


# --- calls ---


async def test_setup_audio_both_ways_transcripts_and_tokens(
    calls: httpx.AsyncClient, gemini: Gemini, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the test's tools only, and instructions of its own: the plugin's mapping, not VOX.2's words
    tools = {
        "ping": _tool("ping", True, lambda c, a, i: {}),
        "ask": _tool("ask", False, lambda c, a, i: {}),
    }
    monkeypatch.setattr(voice_tools, "TOOLS", tools)
    monkeypatch.setattr(voice_tools, "catalog", lambda conn, scope: [])
    monkeypatch.setattr(voice_tools, "instructions", lambda conn, space, policy: "Be brief.")
    heard_audio: list[bytes] = []

    async def script(line: Line, n: int) -> None:
        await line.start()
        audio = await line.until("realtimeInput")
        assert audio["audio"]["mimeType"] == "audio/pcm;rate=16000"
        heard_audio.append(base64.b64decode(audio["audio"]["data"]))
        await line.send(_content(inputTranscription={"text": "Buenos "}))
        await line.send(_content(inputTranscription={"text": "días"}))
        await line.send(_audio(PCM_OUT))
        await line.send(_content(outputTranscription={"text": "Hola, "}))
        await line.send(_content(outputTranscription={"text": "¿qué tal?"}))
        await line.send(_content(generationComplete=True))
        usage = {"promptTokenCount": 120, "responseTokenCount": 30, "totalTokenCount": 150}
        await line.send({**_content(turnComplete=True), "usageMetadata": usage})
        text = await line.until("realtimeInput")
        assert text == {"text": "Apunta pan"}
        await line.send(_content(outputTranscription={"text": "Apuntado."}))
        usage = {"promptTokenCount": 200, "responseTokenCount": 10, "cachedContentTokenCount": 80}
        await line.send({**_content(turnComplete=True), "usageMetadata": usage})
        await line.hold()

    gemini.script = script
    async with connect_ws(app, "/api/v1/voice", headers=SAME_SITE) as ws:
        ready = await _start(ws)
        await ws.send_bytes(PCM_IN)
        frames = await _until(ws, _is("said", final=True))
        await _until(ws, _is("state", state="listening"))
        await ws.send_json({"type": "text", "text": "Apunta pan"})
        await _until(ws, _is("said", text="Apuntado.", final=True))
        ended = await _hang_up(ws)
    assert ended[-1] == {"type": "ended", "reason": "hung_up"}

    # the address and the key: the key in a header only
    ((uri, headers),) = gemini.dialed
    assert uri == ENDPOINT and KEY not in uri
    assert headers == {"x-goog-api-key": KEY}
    # the setup
    (line,) = gemini.lines
    assert line.setup == {
        "model": "models/gemini-live-1",
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Zephyr"}}},
        },
        "systemInstruction": {"parts": [{"text": "Be brief."}]},
        "realtimeInputConfig": {
            "automaticActivityDetection": {
                "disabled": False, "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
            },
            "activityHandling": "START_OF_ACTIVITY_INTERRUPTS",
        },
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
        "sessionResumption": {},
        "contextWindowCompression": {"slidingWindow": {}},
        "tools": [{"functionDeclarations": [
            {"name": "ping", "description": "The ping tool.",
             "parameters": voice_tools.TOOLS["ping"].parameters, "behavior": "BLOCKING"},
            {"name": "ask", "description": "The ask tool.",
             "parameters": voice_tools.TOOLS["ask"].parameters, "behavior": "NON_BLOCKING"},
        ]}],
    }  # fmt: skip
    # audio both ways, transcripts partial then final once per turn
    assert heard_audio == [PCM_IN]
    assert PCM_OUT in frames
    said = [f for f in frames if isinstance(f, dict) and f["type"] in ("heard", "said", "state")]
    assert said == [
        {"type": "state", "state": "connecting"},
        {"type": "state", "state": "listening"},
        {"type": "heard", "text": "Buenos", "final": False},
        {"type": "heard", "text": "Buenos días", "final": False},
        {"type": "state", "state": "speaking"},
        {"type": "said", "text": "Hola,", "final": False},
        {"type": "said", "text": "Hola, ¿qué tal?", "final": False},
        {"type": "heard", "text": "Buenos días", "final": True},
        {"type": "said", "text": "Hola, ¿qué tal?", "final": True},
    ]
    note = (await calls.get(f"/api/v1/objects/{ready['conversation']}")).json()
    assert _texts(note) == [
        "> Buenos días", "Hola, ¿qué tal?", "> Apunta pan", "Apuntado.",
    ]  # fmt: skip
    # the tokens Gemini reported, summed over the turns, on the call's run
    run = await _ended_run(db_path, ready["conversation"])
    assert (run["status"], run["tokens_in"], run["tokens_out"], run["tokens_cached"]) == (
        "ok", 320, 40, 80,
    )  # fmt: skip
    assert KEY not in json.dumps(dict(run))


async def test_a_blocking_and_a_non_blocking_tool(
    calls: httpx.AsyncClient, gemini: Gemini, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ping(call: voice.Call, args: dict[str, Any], call_id: str) -> dict[str, Any]:
        return {"pong": args.get("n")}

    def ask(call: voice.Call, args: dict[str, Any], call_id: str) -> dict[str, Any]:
        call.later(call_id, "ask", {"answer": "Pan y leche"})  # as VOX.3's assistant will
        return {"started": True}

    monkeypatch.setitem(voice_tools.TOOLS, "ping", _tool("ping", True, ping))
    monkeypatch.setitem(voice_tools.TOOLS, "ask", _tool("ask", False, ask))
    responses: list[dict[str, Any]] = []

    async def script(line: Line, n: int) -> None:
        await line.start()
        await line.send({"toolCall": {"functionCalls": [
            {"id": "fc-1", "name": "ping", "args": {"n": 7}},
            {"id": "fc-2", "name": "ask", "args": {}},
            {"id": "fc-3", "name": "nope", "args": {}},
        ]}})  # fmt: skip
        for _ in range(4):
            responses.extend((await line.until("toolResponse"))["functionResponses"])
        await line.send(_content(outputTranscription={"text": "Pan y leche."}))
        await line.send(_content(turnComplete=True))
        await line.hold()

    gemini.script = script
    async with connect_ws(app, "/api/v1/voice", headers=SAME_SITE) as ws:
        ready = await _start(ws)
        await _until(ws, _is("said", final=True))
        await _hang_up(ws)

    later = {"id": "fc-2", "name": "ask", "response": {"answer": "Pan y leche"},
             "scheduling": "WHEN_IDLE"}  # fmt: skip
    assert later in responses  # the later result, whenever it came back
    assert [r for r in responses if r != later] == [
        {"id": "fc-1", "name": "ping", "response": {"pong": 7}},
        {"id": "fc-2", "name": "ask", "response": {"started": True}, "scheduling": "SILENT"},
        {"id": "fc-3", "name": "nope", "response": {"error": "unknown_tool"}},
    ]
    steps = json.loads((await _ended_run(db_path, ready["conversation"]))["steps"])
    assert [s["text"] for s in steps] == [
        "Ran ping", "Ran ask", "Asked for a tool Gluos does not have",
        "Checked what it may do", "Call ended: hung up",
    ]  # fmt: skip


async def test_go_away_and_a_dropped_socket_resume_the_session(
    calls: httpx.AsyncClient, gemini: Gemini
) -> None:
    async def script(line: Line, n: int) -> None:
        await line.start()
        if n == 0:
            await line.send({"sessionResumptionUpdate": {"newHandle": "h-1", "resumable": True}})
            await line.send(_content(outputTranscription={"text": "Uno."}))
            await line.send(_content(turnComplete=True))
            await line.send({"goAway": {"timeLeft": "1s"}})
            await line.hold()
        elif n == 1:
            await line.send({"sessionResumptionUpdate": {"newHandle": "h-2", "resumable": True}})
            await line.send({"sessionResumptionUpdate": {"newHandle": "", "resumable": False}})
            await asyncio.sleep(0.2)  # let both reach the plugin before
            line.ws.transport.abort()  # the socket drops
        else:
            await line.send(_content(outputTranscription={"text": "Tres."}))
            await line.send(_content(turnComplete=True))
            await line.hold()

    gemini.script = script
    async with connect_ws(app, "/api/v1/voice", headers=SAME_SITE) as ws:
        ready = await _start(ws)
        frames = await _until(ws, _is("said", text="Tres.", final=True))
        ended = await _hang_up(ws)
    assert ended[-1] == {"type": "ended", "reason": "hung_up"}  # the call went on
    states = [f["state"] for f in frames if isinstance(f, dict) and f["type"] == "state"]
    assert states == [
        "connecting", "listening", "reconnecting", "listening", "reconnecting", "listening",
    ]  # fmt: skip
    assert [line.setup["sessionResumption"] for line in gemini.lines] == [
        {}, {"handle": "h-1"}, {"handle": "h-2"},
    ]  # fmt: skip
    note = (await calls.get(f"/api/v1/objects/{ready['conversation']}")).json()
    assert _texts(note) == ["Uno.", "Tres."]


def _finals(frames: list[Any]) -> list[tuple[str, str]]:
    return [(f["type"], f["text"]) for f in frames
            if isinstance(f, dict) and f["type"] in ("heard", "said") and f["final"]]  # fmt: skip


async def test_a_late_transcription_is_the_turn_it_belongs_to_and_never_the_next(
    calls: httpx.AsyncClient, gemini: Gemini, db_path: Path
) -> None:
    """The live call of 2026-12-21 (#1652): Gemini answered the owner's question and ended its turn
    before sending what the owner said; the words came after. They are that turn's heard line,
    before its answer, and the next turn's own words are not mixed with them."""
    question, answer = "¿Y alguna imagen puedes añadir?", "Te confirmo que no puedo."
    next_question, next_answer = "Sí, sí, pero en general.", "Tampoco puedo generar banners."

    async def script(line: Line, n: int) -> None:
        await line.start()
        await line.until("realtimeInput")  # the owner's audio
        await line.send(_audio(PCM_OUT))
        await line.send(_content(outputTranscription={"text": answer}))
        await line.send(_content(generationComplete=True))
        await line.send(_content(turnComplete=True))  # ...and no transcription of the owner yet
        await asyncio.sleep(0.2)
        await line.send(_content(inputTranscription={"text": "¿Y alguna imagen "}))
        await line.send(_content(inputTranscription={"text": "puedes añadir?"}))
        await asyncio.sleep(1.3)  # quiet: that was the whole question
        await line.send(_content(inputTranscription={"text": "Sí, sí, "}))
        await line.send(_content(inputTranscription={"text": "pero en general."}))
        await line.send(_audio(PCM_OUT))
        await line.send(_content(outputTranscription={"text": next_answer}))
        await line.send(_content(generationComplete=True))
        await line.send(_content(turnComplete=True))
        await line.hold()

    gemini.script = script
    async with connect_ws(app, "/api/v1/voice", headers=SAME_SITE) as ws:
        ready = await _start(ws)
        await ws.send_bytes(PCM_IN)
        frames = await _until(ws, _is("said", text=next_answer, final=True))
        await _hang_up(ws)
    # on the client, in the order they were spoken: the question, its answer, the next pair
    assert _finals(frames) == [
        ("heard", question), ("said", answer), ("heard", next_question), ("said", next_answer),
    ]  # fmt: skip
    note = (await calls.get(f"/api/v1/objects/{ready['conversation']}")).json()
    assert _texts(note) == [f"> {question}", answer, f"> {next_question}", next_answer]
    # when each signal came, as offsets only (ms into the call, and a count): never text
    counts = json.loads((await _ended_run(db_path, ready["conversation"]))["counts"])
    assert all(isinstance(v, int) for v in counts.values())
    assert all(re.fullmatch(r"t\d+_[a-z_]+", k) for k in counts)
    t = {k[3:]: v for k, v in counts.items() if k.startswith("t0_")}
    assert t["in_n"] == 2
    assert t["audio_first"] <= t["out_first"] <= t["gen"] <= t["done"] <= t["in_first"]
    assert t["in_first"] <= t["in_last"] <= t["heard"] <= t["said"]  # the answer waited for it
    assert "owed" in t and "interrupted" not in t
    t1 = {k[3:]: v for k, v in counts.items() if k.startswith("t1_")}
    assert t1["in_first"] <= t1["audio_first"] <= t1["gen"] <= t1["done"] and "owed" not in t1
    assert not {question, answer, "imagen"} & set(json.dumps(counts).split('"'))


async def test_a_late_transcription_is_not_the_yes_a_read_back_waits_for(
    calls: httpx.AsyncClient, gemini: Gemini, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VOX.6: the voice reads an act back during the owner's turn, whose words reach it after the
    answer. Those words are what the owner said before the read-back, not their yes."""
    asked: dict[str, Any] = {}

    def readback(call: voice.Call, args: dict[str, Any], call_id: str) -> dict[str, Any]:
        asked["call"] = call
        asked["id"] = call.read_back("answer", call_id, "Q?", "A.", lambda c, conn: {})
        return {"asked": True}

    monkeypatch.setitem(voice_tools.TOOLS, "readback", _tool("readback", True, readback))
    go = asyncio.Event()

    async def script(line: Line, n: int) -> None:
        await line.start()
        await line.until("realtimeInput")
        await line.send({"toolCall": {"functionCalls": [{"id": "fc-1", "name": "readback",
                                                         "args": {}}]}})  # fmt: skip
        await line.until("toolResponse")
        await line.send(_audio(PCM_OUT))
        await line.send(_content(outputTranscription={"text": "¿Lo envío?"}))
        await line.send(_content(generationComplete=True))
        await line.send(_content(turnComplete=True))
        await asyncio.sleep(0.2)
        await line.send(_content(inputTranscription={"text": "Contesta que sí"}))  # late
        await go.wait()
        await line.send(_content(inputTranscription={"text": "Sí"}))  # the yes, in time
        await line.send(_audio(PCM_OUT))
        await line.send(_content(outputTranscription={"text": "Hecho."}))
        await line.send(_content(generationComplete=True))
        await line.send(_content(turnComplete=True))
        await line.hold()

    gemini.script = script
    async with connect_ws(app, "/api/v1/voice", headers=SAME_SITE) as ws:
        await _start(ws)
        await ws.send_bytes(PCM_IN)
        frames = await _until(ws, _is("said", text="¿Lo envío?", final=True))
        assert _finals(frames) == [("heard", "Contesta que sí"), ("said", "¿Lo envío?")]
        call, confirm_id = asked["call"], asked["id"]
        assert call.take(confirm_id) is None  # what the owner said before is not the yes
        go.set()
        await _until(ws, _is("heard", text="Sí", final=True))
        assert call.take(confirm_id) is not None  # a turn spoken after the read-back is
        await _hang_up(ws)


@pytest.mark.parametrize("how", ["closed", "status"])
async def test_a_refused_key_ends_the_call_with_words_to_act_on(
    calls: httpx.AsyncClient, gemini: Gemini, db_path: Path, how: str
) -> None:
    async def script(line: Line, n: int) -> None:
        await line.receive()  # the setup
        await line.ws.close(1008, "API key not valid. Please pass a valid API key.")

    gemini.script = script
    if how == "status":
        gemini.status = HTTPStatus.FORBIDDEN
    async with connect_ws(app, "/api/v1/voice", headers=SAME_SITE) as ws:
        ready = await _start(ws)
        frames = await _until(ws, _is("ended"))
    assert frames[-1] == {
        "type": "ended", "reason": "provider_refused",
        "text": "Gemini Live refused the API key. Change it in Plugins, Gemini Live.",
    }  # fmt: skip
    assert len(gemini.dialed) == 1  # no retry on a refused key
    run = await _ended_run(db_path, ready["conversation"])
    assert run["status"] == "error" and run["error"] == "CallFailed: provider_refused"
    assert KEY not in json.dumps([dict(run), frames])


def test_setup_strips_additional_properties_from_core_tools() -> None:
    """Gemini's BidiGenerateContent rejects ``additionalProperties`` in functionDeclarations."""
    payload = _handler().setup({}, "Be brief.", voice_tools.listed())
    declarations = payload["setup"]["tools"][0]["functionDeclarations"]
    assert declarations
    assert "additionalProperties" not in json.dumps(declarations)


def _handler() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("gemini_live_handler", PLUGIN / "handler.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_setup_sends_the_language_and_asks_spain_for_es_es() -> None:
    def sent(config: dict[str, str]) -> tuple[dict[str, Any], str]:
        message = _handler().setup(config, "Be brief.", [])["setup"]
        text = message["systemInstruction"]["parts"][0]["text"]
        return message["generationConfig"]["speechConfig"], text

    speech, text = sent({})
    assert "languageCode" not in speech and text == "Be brief."
    speech, text = sent({"language": "en-GB"})
    assert speech["languageCode"] == "en-GB" and text == "Be brief."
    speech, text = sent({"language": "es-ES"})
    assert speech["languageCode"] == "es-ES"
    assert text.startswith("Be brief.\n\n") and "España" in text
    assert speech["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Zephyr"


VOICES = [  # aistudio.google.com/docs/speech-generation (Prebuilt voices), read 2027-01-01
    "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe",
    "Enceladus", "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi",
    "Laomedeia", "Achernar", "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird",
    "Zubenelgenubi", "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat",
]  # fmt: skip


def test_the_voice_is_a_choice_and_one_saved_outside_it_is_still_sent() -> None:
    """PST.9: the page offers the prebuilt voices; a name saved before 0.2.0 keeps being sent."""
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    voice = manifest["config_schema"]["properties"]["voice"]
    assert voice == {"title": "Voice", "type": "string", "enum": VOICES, "default": "Zephyr"}
    speech = _handler().setup({"voice": "Fola"}, "Be brief.", [])["setup"]["generationConfig"]
    assert speech["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Fola"


def test_a_noise_or_glus_own_echo_is_harder_to_take_for_the_owner_who_still_cuts_in() -> None:
    realtime = _handler().setup({}, "Be brief.", [])["setup"]["realtimeInputConfig"]
    detection = realtime["automaticActivityDetection"]
    assert detection["disabled"] is False
    assert detection["startOfSpeechSensitivity"] == "START_SENSITIVITY_LOW"
    assert realtime["activityHandling"] == "START_OF_ACTIVITY_INTERRUPTS"
