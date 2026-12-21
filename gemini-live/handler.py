"""Gemini Live: the voice of a call (VOX.4), Google's Live API behind GlueOS's relay.

``handle`` serves one call through ``ctx.call`` (``glueos.domain.voice.Call``) on the call's own
thread: it opens Gemini Live's ``BidiGenerateContent`` WebSocket from the server, the key in the
``x-goog-api-key`` header (never in the address, never in a log), and relays until the call ends:

- the owner's audio (PCM16 16 kHz) goes to Gemini as realtime input, Gemini's (24 kHz) is played;
- its transcriptions are ``heard`` and ``said``, partial while they grow, final once per turn;
- the owner speaking over it is ``interrupted``; a tool call runs ``call.run_tool`` and answers;
  the later result of a tool that does not hold the line is answered scheduled ``WHEN_IDLE``;
- ``goAway`` or a dropped socket is ``reconnecting``, then the session resumed with its last
  handle; a refused key ends the call with ``call.refuse`` and words the owner can act on;
- the tokens Gemini reports are summed per turn and put on the call's run (``call.usage``).

Everything runs on one asyncio loop on the call's thread, so a tool runs on the call's own
database connection. Nothing here logs what the owner or Gemini said.
"""

import asyncio
import base64
import contextlib
import json

import websockets.asyncio.client
import websockets.exceptions

HOST = "wss://generativelanguage.googleapis.com"
PATH = "/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent"
CLASS = "gemini_live"  # external:gemini_live: the owner's voice goes to Google
MODEL, VERSION, VOICE = "gemini-live-1", "v1beta", "Zephyr"
IN_MIME = "audio/pcm;rate=16000"
OPEN_SEC = 15.0  # the socket and Gemini's setupComplete must come this soon
TRIES = 3  # failed connections in a row before the call ends as the voice failing
WAIT_SEC = 0.25  # how long the pump waits on call.receive, so an end is seen soon

KEY_REFUSED = "Gemini Live refused the API key. Change it in Plugins, Gemini Live."
REFUSED = "Gemini Live refused the call. Check the API key and the model in Plugins, Gemini Live."
SETTINGS = (
    "Gemini Live did not accept its settings. Check the model, the API version and the voice in"
    " Plugins, Gemini Live."
)
QUOTA = "Gemini Live says the key has no quota left. Try again later, or change the key in Plugins."
OFF = "Talking through Gemini Live is turned off in Autonomy. Turn it back on there to talk."
# languageCode alone left gemini-4-live's Spanish neutral (tested 2026-12-21, #1622): the accent
# and words of Spain came only with this line in the instructions
ACCENTS = {"es-ES": "Habla español de España (castellano peninsular), con su acento y su léxico."}


class Refused(Exception):
    """Gemini refused the call: ``text`` tells the owner what to change."""

    def __init__(self, text):
        super().__init__("refused")
        self.text = text


class Reconnect(Exception):
    """The connection ended (goAway, dropped): resume the session."""


def handle(ctx, trigger, payload):
    call = ctx.call
    if ctx.gate(CLASS).verdict == "deny":  # talking is the owner's say-so: only "never" stops it
        call.refuse(OFF)
        return None
    try:
        asyncio.run(Session(ctx.config or {}, call).run())
    except Refused as refused:
        call.refuse(refused.text)
    return None


# the keys of Gemini's Schema proto; a JSON Schema key outside them is refused, so it is dropped
KEYS = {
    "type", "format", "title", "description", "nullable", "enum", "maxItems", "minItems",
    "properties", "required", "minProperties", "maxProperties", "minLength", "maxLength",
    "pattern", "example", "anyOf", "propertyOrdering", "default", "items", "minimum", "maximum",
}  # fmt: skip
ANY = [{"type": t} for t in ("string", "number", "boolean", "object")]  # a value of any type


def _gemini_schema(schema, defs=None, seen=()):
    """A tool's JSON Schema as Gemini's Schema proto takes it: ``$ref`` inlined from ``$defs``
    (a recursive one becomes an object), ``oneOf`` as ``anyOf``, a string ``const`` as an
    ``enum``, a list of types as the first with ``nullable``, a schema of no type as ``anyOf``
    the plain types, and every other key it rejects (``additionalProperties``, ``$schema``...)
    dropped."""
    if isinstance(schema, list):
        return [_gemini_schema(item, defs, seen) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if defs is None:
        defs = schema.get("$defs") or {}
    ref = schema.get("$ref")
    if isinstance(ref, str):
        name = ref.rsplit("/", 1)[-1]
        if name in seen or name not in defs:
            return {"type": "object"}
        rest = {k: v for k, v in schema.items() if k != "$ref"}
        return _gemini_schema({**defs[name], **rest}, defs, (*seen, name))
    out = {}
    for key, value in schema.items():
        if key == "properties" and isinstance(value, dict):
            out[key] = {name: _gemini_schema(v, defs, seen) for name, v in value.items()}
        elif key in ("anyOf", "oneOf") and isinstance(value, list):
            out["anyOf"] = _gemini_schema(value, defs, seen)
        elif key == "items":
            out[key] = _gemini_schema(value, defs, seen)
        elif key == "const" and isinstance(value, str):
            out["enum"] = [value]
        elif key in KEYS:
            out[key] = value
    if isinstance(out.get("type"), list):
        types = [t for t in out["type"] if t != "null"]
        out["type"] = types[0] if types else "string"
        if len(types) < len(schema["type"]):
            out["nullable"] = True
    if not any(k in out for k in ("type", "anyOf", "enum")):
        out["anyOf"] = ANY
    return out


def setup(config, instructions, tools, handle_=None):
    """The first message of a session: the model, its voice and language, the call's instructions
    and tools, transcription both ways, the owner always interrupting, resumption and a sliding
    window."""
    model = str(config.get("model") or MODEL)
    voice = str(config.get("voice") or VOICE)
    language = str(config.get("language") or "")
    declarations = [
        {
            "name": t["name"],
            "description": t["description"],
            "parameters": _gemini_schema(t["parameters"]),
            "behavior": "BLOCKING" if t.get("blocking", True) else "NON_BLOCKING",
        }
        for t in tools
    ]
    resumption = {"handle": handle_} if handle_ else {}
    speech = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}
    if language:
        speech["languageCode"] = language
    if accent := ACCENTS.get(language):
        instructions = f"{instructions}\n\n{accent}"
    message = {
        "model": model if model.startswith("models/") else f"models/{model}",
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": speech,
        },
        "systemInstruction": {"parts": [{"text": instructions}]},
        "realtimeInputConfig": {
            "automaticActivityDetection": {"disabled": False},
            "activityHandling": "START_OF_ACTIVITY_INTERRUPTS",
        },
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
        "sessionResumption": resumption,
        "contextWindowCompression": {"slidingWindow": {}},
    }
    if declarations:
        message["tools"] = [{"functionDeclarations": declarations}]
    return {"setup": message}


def tool_response(call_id, name, result, scheduling=None):
    answer = {"id": call_id, "name": name, "response": result}
    if scheduling:
        answer["scheduling"] = scheduling
    return {"toolResponse": {"functionResponses": [answer]}}


class Session:
    def __init__(self, config, call):
        self.config, self.call = config, call
        self.key = str(config.get("api_key") or "")
        version = str(config.get("api_version") or VERSION)
        self.url = HOST + PATH.format(version=version)
        self.blocking = {t["name"]: t.get("blocking", True) for t in call.tools}
        self.resume = None  # the last resumption handle Gemini gave
        self.heard, self.said = "", ""  # the turns as they grow
        self.speaking = False
        self.totals = [0, 0, 0]  # tokens in, out, cached: summed over the call's turns
        self.turn_usage = None  # the last usageMetadata of the turn going on
        self.inbox = None
        self.heard_from = False  # Gemini sent something on this connection after its setup

    async def run(self):
        if not self.key:
            raise Refused(KEY_REFUSED)
        self.inbox = asyncio.Queue()
        feeder = asyncio.create_task(self.feed())
        try:
            failures = 0
            self.call.state("connecting")
            while True:
                self.heard_from = False
                try:
                    ws = await self.open()
                except (OSError, TimeoutError, websockets.exceptions.WebSocketException):
                    ws = None
                if ws is not None:
                    self.call.state("listening")
                    try:
                        if await self.serve(ws) == "end":
                            return
                    finally:
                        await ws.close()
                    self.flush()
                if self.call.over:
                    return
                # a connection that ended before Gemini said anything counts as a failed one
                failures = 0 if self.heard_from else failures + 1
                if failures >= TRIES:
                    raise ConnectionError("Gemini Live could not be reached") from None
                self.call.state("reconnecting")
                await asyncio.sleep(0.5 * failures)
        finally:
            feeder.cancel()
            self.count_turn()

    async def feed(self):
        """Hand what comes from the owner (a blocking queue) to the loop."""
        while True:
            item = await asyncio.to_thread(self.call.receive, WAIT_SEC)
            if item is not None:
                await self.inbox.put(item)
                if item.kind == "end":
                    return

    async def open(self):
        """A socket with the session set up (resumed when there is a handle)."""
        try:
            ws = await websockets.asyncio.client.connect(
                self.url,
                additional_headers={"x-goog-api-key": self.key},
                open_timeout=OPEN_SEC,
                max_size=16 * 1024 * 1024,
            )
        except websockets.exceptions.InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise Refused(KEY_REFUSED) from None
            if status in (400, 404):
                raise Refused(SETTINGS) from None
            if status == 429:
                raise Refused(QUOTA) from None
            raise
        try:
            await ws.send(json.dumps(setup(self.config, self.call.instructions, self.call.tools,
                                           self.resume)))  # fmt: skip
            async with asyncio.timeout(OPEN_SEC):
                while True:
                    message = _parse(await ws.recv())
                    if "setupComplete" in message:
                        return ws
        except websockets.exceptions.ConnectionClosed as closed:
            refused(closed, setting_up=True)  # raises when Gemini refused the setup
            raise
        except BaseException:
            await ws.close()
            raise

    async def serve(self, ws):
        """Relay until the call ends ("end") or the connection does (``Reconnect``, "again")."""
        sender = asyncio.create_task(self.send(ws))
        reader = asyncio.create_task(self.read(ws))
        done, _ = await asyncio.wait({sender, reader}, return_when=asyncio.FIRST_COMPLETED)
        for task in (sender, reader):
            if task not in done:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        finished = sender if sender in done else reader  # the call ending wins
        try:
            return finished.result()
        except Reconnect:
            return "again"
        except websockets.exceptions.ConnectionClosed as closed:
            refused(closed, setting_up=False)
            return "again"

    async def send(self, ws):
        """What the owner does, to Gemini; "end" when the call is over."""
        while True:
            item = await self.inbox.get()
            if item.kind == "end":
                return "end"
            if item.kind == "audio":
                data = base64.b64encode(item.pcm).decode("ascii")
                await ws.send(json.dumps({"realtimeInput": {"audio": {"mimeType": IN_MIME,
                                                                      "data": data}}}))  # fmt: skip
            elif item.kind == "text":
                self.flush_heard()
                self.call.heard(item.text, final=True)
                await ws.send(json.dumps({"realtimeInput": {"text": item.text}}))
            elif item.kind == "mute" and item.muted:
                await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
            elif item.kind == "tool_result":
                response = tool_response(item.call_id, item.name, item.result, "WHEN_IDLE")
                await ws.send(json.dumps(response))

    async def read(self, ws):
        """What Gemini sends, to the call, until the connection ends (``Reconnect``)."""
        async for raw in ws:
            self.heard_from = True
            message = _parse(raw)
            if "usageMetadata" in message:
                self.turn_usage = message["usageMetadata"]
            update = message.get("sessionResumptionUpdate")
            if isinstance(update, dict) and update.get("resumable") and update.get("newHandle"):
                self.resume = update["newHandle"]
            content = message.get("serverContent")
            if isinstance(content, dict):
                self.content(content)
            calls = (message.get("toolCall") or {}).get("functionCalls") or []
            for fc in calls:
                await self.tool(ws, fc)
            if "goAway" in message:
                raise Reconnect()
        raise Reconnect()  # Gemini closed the socket

    def content(self, content):
        call = self.call
        for part in (content.get("modelTurn") or {}).get("parts") or []:
            inline = part.get("inlineData") or {}
            if str(inline.get("mimeType", "")).startswith("audio/pcm") and inline.get("data"):
                if not self.speaking:
                    self.speaking = True
                    call.state("speaking")
                call.play(base64.b64decode(inline["data"]))
        heard = (content.get("inputTranscription") or {}).get("text")
        if heard:
            self.heard += heard
            call.heard(self.heard.strip(), final=False)
        said = (content.get("outputTranscription") or {}).get("text")
        if said:
            self.said += said
            call.said(self.said.strip(), final=False)
        if content.get("interrupted"):
            call.interrupted()
            self.flush()
            self.speaking = False
            call.state("listening")
        if content.get("generationComplete"):
            self.flush()
        if content.get("turnComplete"):
            self.flush()
            self.count_turn()
            if self.speaking:
                self.speaking = False
                call.state("listening")

    async def tool(self, ws, fc):
        name, call_id = str(fc.get("name") or ""), str(fc.get("id") or "")
        args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
        self.flush_heard()  # the owner's turn ended with what asked for the tool
        result = self.call.run_tool(name, args, call_id)
        held = self.blocking.get(name, True)
        await ws.send(json.dumps(tool_response(call_id, name, result, None if held else "SILENT")))

    def flush_heard(self):
        if self.heard.strip():
            self.call.heard(self.heard.strip(), final=True)
        self.heard = ""

    def flush(self):
        """End the turns going on: the owner's first, then what Gemini said."""
        self.flush_heard()
        if self.said.strip():
            self.call.said(self.said.strip(), final=True)
        self.said = ""

    def count_turn(self):
        """Add the finished turn's tokens to the call's and put the totals on the run."""
        usage, self.turn_usage = self.turn_usage, None
        if not isinstance(usage, dict):
            return
        tokens_in = _int(usage, "promptTokenCount") + _int(usage, "toolUsePromptTokenCount")
        tokens_out = _int(usage, "responseTokenCount") + _int(usage, "thoughtsTokenCount")
        cached = _int(usage, "cachedContentTokenCount")
        self.totals = [self.totals[0] + tokens_in, self.totals[1] + tokens_out,
                       self.totals[2] + cached]  # fmt: skip
        self.call.usage(self.totals[0], self.totals[1], self.totals[2])


def refused(closed, *, setting_up):
    """Raise ``Refused`` when Gemini closed the socket refusing the key or, while ``setting_up``,
    the call (1008: credentials, a model it will not serve) or its settings (1007). During a
    call a 1008 is also a long silence (a muted microphone): that one is resumed."""
    frame = closed.rcvd
    if frame is None:
        return
    about_key = "key" in (frame.reason or "").lower()
    if frame.code == 1008 and (about_key or setting_up):
        raise Refused(KEY_REFUSED if about_key else REFUSED)
    if frame.code == 1007 and setting_up:
        raise Refused(SETTINGS)


def _parse(raw):
    try:
        message = json.loads(raw)
    except ValueError:
        return {}
    return message if isinstance(message, dict) else {}


def _int(usage, name):
    value = usage.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
