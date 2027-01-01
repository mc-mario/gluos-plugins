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
- the tokens Gemini reports are summed per turn and put on the call's run (``call.usage``);
- when each turn's chunks and signals arrived (``stamps``) goes on the run as offsets in ms, never
  as text, so a call can be read afterwards (``call.timing``, VOX.9).

Gemini's transcription of the owner can come after the model has answered, so a turn whose answer
ended with no transcription yet is *owed* its heard line: the chunks that come next are that
turn's, and its said line waits behind them, so the lines reach the client and the note in the
order they were spoken (VOX.9). The chunks are told apart by quiet (``SETTLE_SEC``), the wait is
bounded (``HOLD_SEC``).

The settings page's check (``{"type": "check"}``) is one ``GET`` of the model's own resource on
Gemini's REST API, the key in the same header, with a short timeout: whether the key is taken and
the model known. It opens no call and sends no voice.

Everything runs on one asyncio loop on the call's thread, so a tool runs on the call's own
database connection. Nothing here logs what the owner or Gemini said.
"""

import asyncio
import base64
import collections
import contextlib
import dataclasses
import json
import time
import urllib.error
import urllib.parse
import urllib.request

import websockets.asyncio.client
import websockets.exceptions

HOST = "wss://generativelanguage.googleapis.com"
PATH = "/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent"
CLASS = "gemini_live"  # external:gemini_live: the owner's voice goes to Google
MODEL, VERSION, VOICE = "gemini-live-1", "v1beta", "Zephyr"
# voice is a choice of the 30 prebuilt voices since 0.2.0; a name saved before outside them is
# still sent as it is (Gemini Live 1 knows more), so a call keeps the voice the owner had.
IN_MIME = "audio/pcm;rate=16000"
OPEN_SEC = 15.0  # the socket and Gemini's setupComplete must come this soon
TRIES = 3  # failed connections in a row before the call ends as the voice failing
WAIT_SEC = 0.25  # how long the pump waits on call.receive, so an end is seen soon
SETTLE_SEC = 0.8  # quiet after the last late chunk that closes an owed turn's heard line
HOLD_SEC = 4.0  # the longest an owed turn waits for a transcription that never comes
TICK_SEC = 0.1  # how often the owed turns are looked at
TURNS_STAMPED = 40  # turns of a call whose timing goes on its run (a long call keeps its first)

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


@dataclasses.dataclass
class Owed:
    """A turn Gemini answered before it sent what the owner said: ``k`` is Gemini's turn
    number, ``said`` the answer held back, ``at`` when the answer ended, ``opened`` how many
    read-backs the call had made when the turn began (``Call.heard``'s ``since``)."""

    k: int
    said: str
    at: float
    opened: int
    wait: bool = True  # False: a turn no owner's words are owed to (a tool's later answer)


class Refused(Exception):
    """Gemini refused the call: ``text`` tells the owner what to change."""

    def __init__(self, text):
        super().__init__("refused")
        self.text = text


class Reconnect(Exception):
    """The connection ended (goAway, dropped): resume the session."""


def handle(ctx, trigger, payload):
    if trigger["type"] == "check":  # settings typed or saved, under check: read only
        return check(ctx.config or {})
    call = ctx.call
    if ctx.gate(CLASS).verdict == "deny":  # talking is the owner's say-so: only "never" stops it
        call.refuse(OFF)
        return None
    try:
        asyncio.run(Session(ctx.config or {}, call).run())
    except Refused as refused:
        call.refuse(refused.text)
    return None


# --- the settings page's check ---

REST = "https://generativelanguage.googleapis.com"
CHECK_TIMEOUT = 6  # one call, well under the 15 s the server gives a check
CHECK_PART = {"id": "gemini", "title": "Gemini"}  # the id of the page's group
NO_KEY = "Write the Gemini API key: make one in Google AI Studio, https://aistudio.google.com/apikey."
KEY_NOT_TAKEN = (
    "Gemini does not take this key. Make one in Google AI Studio, Get API key:"
    " https://aistudio.google.com/apikey."
)
NO_MODEL = "Gemini does not know this model. Write a fixed Live model, such as gemini-live-1."
NOT_LIVE = "This model does not talk live. Write a Live model, such as gemini-live-1."


def check(config):
    """The page's check: one part, the Gemini group, from one read of the model (``GET
    /{version}/models/{model}``). Its words never carry the key."""
    key = str(config.get("api_key") or "").strip()
    if not key:
        return _checked(False, "No API key", ("api_key", NO_KEY))
    model = str(config.get("model") or MODEL).removeprefix("models/")
    version = str(config.get("api_version") or VERSION)
    address = f"{REST}/{version}/models/{urllib.parse.quote(model, safe='')}"
    request = urllib.request.Request(address, headers={"x-goog-api-key": key})
    try:
        with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT) as response:
            found = json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as err:
        said = _said(err)
        if err.code in (401, 403) or "API_KEY" in said:
            return _checked(False, "It does not take the key", ("api_key", KEY_NOT_TAKEN))
        if err.code == 404:
            return _checked(False, "It does not know the model", ("model", NO_MODEL))
        if err.code == 429:
            return _checked(False, "The key has no quota left now: try again later")
        return _checked(False, "Gemini answers with an error: try again in a while")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return _checked(False, "Gemini does not answer: try again in a while")
    ways = found.get("supportedGenerationMethods") if isinstance(found, dict) else None
    if isinstance(ways, list) and ways and "bidiGenerateContent" not in ways:
        return _checked(False, "The model does not talk live", ("model", NOT_LIVE))
    return _checked(True, "Connected")


def _said(err):
    """What Gemini's error says of itself (its status and reasons), never shown to the owner."""
    try:
        return err.read(20_000).decode("utf-8", "replace")
    except Exception:
        return ""


def _checked(ok, says, problem=None):
    problems = [{"key": problem[0], "message": problem[1]}] if problem else []
    return {"parts": [{**CHECK_PART, "ok": ok, "says": says}], "problems": problems}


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
    window. Start of speech is the less sensitive setting: on a phone's loudspeaker the default
    took a noise or the tail of Glu's own voice for the owner, cut Glu off and talked over
    itself."""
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
            "automaticActivityDetection": {
                "disabled": False,
                "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
            },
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
        self.t0 = time.monotonic()
        self.k = 0  # Gemini's turn number: the turns ended so far (turnComplete, interrupted)
        self.stamps: dict[int, dict[str, int]] = {}  # per turn: name -> ms (or a count)
        self.owed: collections.deque[Owed] = collections.deque()
        self.opened = call.readbacks  # read-backs made when the turn going on began
        self.answered = False  # the model has played or said something in this turn
        self.had_heard = False  # this turn's heard line is out (a final, or typed)
        self.asked_by_tool = False  # this turn answers a tool's later result, not the owner
        self.audio_sent = False  # the owner's audio went to Gemini in this turn
        self.heard_at = 0.0  # when the last chunk of the owner's transcription came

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
            self.put_stamps()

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
        ticker = asyncio.create_task(self.tick())
        done, _ = await asyncio.wait({sender, reader}, return_when=asyncio.FIRST_COMPLETED)
        for task in (sender, reader, ticker):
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

    async def tick(self):
        """Close the owed turns whose transcription has settled or is not coming."""
        while True:
            await asyncio.sleep(TICK_SEC)
            self.settle()

    async def send(self, ws):
        """What the owner does, to Gemini; "end" when the call is over."""
        while True:
            item = await self.inbox.get()
            if item.kind == "end":
                return "end"
            if item.kind == "audio":
                self.audio_sent = True
                data = base64.b64encode(item.pcm).decode("ascii")
                await ws.send(json.dumps({"realtimeInput": {"audio": {"mimeType": IN_MIME,
                                                                      "data": data}}}))  # fmt: skip
            elif item.kind == "text":
                self.settle(force=True)
                self.flush_heard()
                self.call.heard(item.text, final=True)
                self.had_heard = True
                await ws.send(json.dumps({"realtimeInput": {"text": item.text}}))
            elif item.kind == "mute" and item.muted:
                await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
            elif item.kind == "tool_result":
                self.asked_by_tool = not self.had_heard  # its answer is not an owner's turn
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
                self.answered = True
                self.stamp(self.k, "audio_first")
                if not self.speaking:
                    self.speaking = True
                    call.state("speaking")
                call.play(base64.b64decode(inline["data"]))
        heard = (content.get("inputTranscription") or {}).get("text")
        if heard:
            # a turn owed its heard line gets the chunks, by Gemini's turn order, not arrival
            target = self.owed[0].k if self.owed else self.k
            self.stamp(target, "in_first")
            self.stamp(target, "in_last", first=False)
            self.count(target, "in_n")
            self.heard += heard
            self.heard_at = time.monotonic()
            call.heard(self.heard.strip(), final=False)
        said = (content.get("outputTranscription") or {}).get("text")
        if said:
            self.answered = True
            self.stamp(self.k, "out_first")
            self.said += said
            call.said(self.said.strip(), final=False)
        if content.get("interrupted"):
            self.stamp(self.k, "interrupted")
            call.interrupted()
            self.close_turn()
            self.end_turn()
            self.speaking = False
            call.state("listening")
        if content.get("generationComplete"):
            self.stamp(self.k, "gen")
            self.close_turn()
        if content.get("turnComplete"):
            self.stamp(self.k, "done")
            self.close_turn()
            self.count_turn()
            self.end_turn()
            if self.speaking:
                self.speaking = False
                call.state("listening")

    async def tool(self, ws, fc):
        name, call_id = str(fc.get("name") or ""), str(fc.get("id") or "")
        args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
        if not self.owed:  # else what came is a turn owed's, and waits for it
            self.flush_heard()  # the owner's turn ended with what asked for the tool
        result = self.call.run_tool(name, args, call_id)
        held = self.blocking.get(name, True)
        await ws.send(json.dumps(tool_response(call_id, name, result, None if held else "SILENT")))

    def stamp(self, k, name, *, first=True):
        """When ``name`` happened in turn ``k``, in ms since the call began (the first time, or the
        last with ``first=False``). Offsets only: nothing said is kept."""
        if k >= TURNS_STAMPED:
            return
        ms = round((time.monotonic() - self.t0) * 1000)
        turn = self.stamps.setdefault(k, {})
        if not first or name not in turn:
            turn[name] = ms

    def count(self, k, name):
        if k < TURNS_STAMPED:
            turn = self.stamps.setdefault(k, {})
            turn[name] = turn.get(name, 0) + 1

    def put_stamps(self):
        """The turns' timing on the call's run, as counts (``t3_done`` is ms into the call)."""
        counts = {f"t{k}_{name}": ms for k, turn in sorted(self.stamps.items())
                  for name, ms in turn.items()}  # fmt: skip
        if counts:
            self.call.timing(counts)

    def flush_heard(self, since=None):
        """The owner's words so far are their turn's final heard line (``since``: the read-backs
        its turn began after, when it comes late)."""
        words = self.heard.strip()
        self.heard = ""
        if words:
            self.call.heard(words, final=True, since=since)
            if since is None:
                self.had_heard = True
        return words

    def close_turn(self):
        """The model finished answering (generationComplete, turnComplete, interrupted): the
        owner's heard line, then the model's said line. A voice turn with no transcription yet is
        owed it: the answer waits (``Owed``) behind every turn owed before it."""
        said, self.said = self.said.strip(), ""
        answered, self.answered = self.answered, False
        if not self.owed and (self.heard.strip() or not answered):
            self.flush_heard()
            if said:
                self.call.said(said, final=True)
            return
        if not answered and not said:
            return
        owner = self.audio_sent and not self.had_heard and not self.asked_by_tool
        if not self.owed and not owner:
            if said:
                self.call.said(said, final=True)
            return
        self.owed.append(Owed(self.k, said, time.monotonic(), self.opened, wait=owner))
        self.stamp(self.k, "owed")

    def settle(self, *, force=False):
        """Close owed turns, oldest first: the chunks that came are the first one's heard line once
        they have been quiet (``SETTLE_SEC``), or ``HOLD_SEC`` passed with none; ``force`` closes
        them all now. Each is its heard line (if any), then its said line."""
        while self.owed:
            now = time.monotonic()
            entry = self.owed[0]
            has = bool(self.heard.strip())
            if entry.wait and not (force or (has and now - self.heard_at >= SETTLE_SEC)
                                   or (not has and now - entry.at >= HOLD_SEC)):  # fmt: skip
                return
            self.owed.popleft()
            if entry.wait and self.flush_heard(since=entry.opened):
                self.stamp(entry.k, "heard")
            if entry.said:
                self.call.said(entry.said, final=True)
                self.stamp(entry.k, "said")

    def end_turn(self):
        """Gemini's turn ended: the next one is numbered after it."""
        if any(name in self.stamps.get(self.k, ()) for name in ("in_first", "audio_first", "out_first")):
            self.k += 1
        self.answered = False
        self.had_heard = False
        self.asked_by_tool = False
        self.audio_sent = False
        self.opened = self.call.readbacks
        self.put_stamps()

    def flush(self):
        """End every turn going on, as the connection ends: the owed first, then the owner's, then
        what Gemini said."""
        self.close_turn()
        self.settle(force=True)
        self.flush_heard()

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
