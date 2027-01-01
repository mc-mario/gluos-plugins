"""Write down each voice capture: speech-to-text on ``on_ingest`` audio. No model calls of GlueOS.

Runs in the background worker after the capture is saved, never in the capture request. For each
audio attachment of the capture it reads the bytes (``objects:read``), hands them to the engine the
config picks and stores the text with ``ctx.write_transcript`` (``attachments:write_transcript``),
which makes the note searchable by what was said. Where the engine gives times, the transcript is
kept phrase by phrase (``segments``): sentences cut at the words that end one when it gives each
word's time, else the engine's own segments (a Parakeet server's are 17-second chunks, not phrases).

The owner's ``words`` (names it should expect) go to the engine as hints, and the owner's
``corrections`` (from, to) are applied whole word, case aside, to the text and to every phrase after
any engine. ``on_transcript_corrected`` with ``learn`` (the owner pressed Add on a correction) adds
each corrected word to ``words`` and each pair to ``corrections`` with ``ctx.set_config``, so the
plugin's settings page shows them and the owner can remove them. A recording transcribed before is
left as it is.

Engines (``engine`` in the config):

* ``local`` (the default): faster-whisper on this server, an optional dependency that is not
  installed by default (``uv sync --extra transcribe``). The model (``model``, default ``small``)
  is downloaded once on first use and kept loaded in the worker.
* ``remote``: an OpenAI-compatible ``POST <remote_url>/audio/transcriptions`` (OpenAI, Groq, a
  self-hosted whisper server), multipart, with ``remote_key`` as a Bearer token when given. The
  address is the owner's own choice, so it may be on their network.

A missing engine, a service that fails or an answer that cannot be read raises
:class:`TranscribeError` in plain words (``for_owner``), so the runtime records it in
``source_health`` and the plugin's page in Settings shows it. The words
never quote the key or the service's address.

The settings page's check (``{"type": "check"}``, :func:`check`) asks the remote engine's service
for its models list (``GET <remote_url>/models``, never audio); the local engine makes no call and
says which model it uses.

Each recording is said to be ``pending`` (``ctx.set_transcription``, plugin API 1.3.0) before the
engine starts, so its note shows *Transcribing…*, and ``failed`` before the error is raised, so it
shows *Couldn't transcribe this recording.* with Try again, which runs ``on_ingest`` again with
that recording alone. ``write_transcript`` drops the state. Nothing is retried by itself.
"""

import contextlib
import io
import json
import mimetypes
import re
import urllib.error
import urllib.request
import uuid

TIMEOUT_SECONDS = 120  # one remote transcription
MAX_ANSWER = 2_000_000  # bytes of a service's answer read
USER_AGENT = "GlueOS transcribe"  # generic: nothing about the person
# what the OpenAI endpoint recognises by file name; anything else is sent as its subtype
EXTENSIONS = {
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a",
    "audio/m4a": "m4a", "audio/aac": "m4a", "audio/wav": "wav", "audio/x-wav": "wav",
    "audio/wave": "wav", "audio/vnd.wave": "wav", "audio/webm": "webm", "audio/ogg": "ogg",
    "audio/opus": "ogg", "audio/flac": "flac", "audio/x-flac": "flac",
}  # fmt: skip
SENTENCE_END = (".", "?", "!", "…")  # a word ending in one closes a phrase
CLOSERS = "\"'»”’)]"  # after the mark: 'sí.»' still ends one
MISSING_LOCAL = (
    "the local engine is not installed: install faster-whisper on the server"
    " (uv sync --extra transcribe, or build the image with EXTRAS=transcribe),"
    " or set the engine to remote"
)


# The local models the settings page offers (``model``'s enum). A name saved before 0.4.0 outside
# them is still handed to faster-whisper as it is, so a custom model keeps transcribing.
MODELS = ("tiny", "base", "small", "medium", "large-v3")


class TranscribeError(Exception):
    """A transcription that cannot be done; the message is for the owner, in plain words."""

    for_owner = True  # the plugin's page in Settings shows it (#525)


def set_transcription(ctx, attachment_id, state):
    setter = getattr(ctx, "set_transcription", None)
    if callable(setter):
        setter(attachment_id, state)


def handle(ctx, trigger, payload):
    if trigger["type"] == "check":  # settings typed or saved, under check: read only, nothing saved
        return check(ctx.config)
    if trigger["type"] == "on_transcript_corrected":
        return learn(ctx, payload)
    if trigger["type"] == "tool":
        attachment_id = (payload.get("attachment_id") or "").strip()
        audio = [{"id": attachment_id, "kind": "audio"}] if attachment_id else []
    else:
        audio = [a for a in payload.get("attachments", []) if a.get("kind") == "audio"]
    if not audio:
        return {"transcribed": 0}
    for attachment in audio:
        set_transcription(ctx, attachment["id"], "pending")
    done = 0
    try:
        words, corrections = vocabulary(ctx)
        engine = pick_engine(ctx.config, words)  # before any bytes: a missing engine says so
        fix = corrector(corrections)
        for attachment in audio:
            data, mime = ctx.read_attachment(attachment["id"])
            text, segments = engine(data, mime or "audio/webm")
            if segments:
                segments = [{**s, "text": fix(s["text"])} for s in segments]
            ctx.write_transcript(attachment["id"], fix(text), segments=segments)
            done += 1
    except Exception:
        for attachment in audio[done:]:
            with contextlib.suppress(LookupError):  # removed meanwhile: nothing to show it on
                set_transcription(ctx, attachment["id"], "failed")
        raise
    return {"transcribed": done}


# --- the settings page's check ----------------------------------------------------------------

CHECK_TIMEOUT = 6  # one call, well under the 15 s the server gives a check
CHECK_PART = {"id": "engine", "title": "Engine"}  # the id of the page's group
NO_ADDRESS = "Write the service's address, such as https://api.openai.com/v1."
NOTHING_THERE = (
    "Nothing answers at this address as a speech-to-text service. It should end in /v1, such as"
    " https://api.openai.com/v1."
)
KEY_REFUSED = "The service does not take this key. Copy it again, whole, from the service."
FENCED = "Gluos keeps it from your network: allow it on this page"
KEY_ASKED = "The service asks for a key: write it here."
NOT_LISTED = "The service does not list this model. Write one it has, such as whisper-1 at OpenAI."


def check(config):
    """One part, the page's Engine group. Local: which model, no call. Remote: one ``GET
    <remote_url>/models`` with the key, a short timeout and no audio; a model the list leaves out
    is said under the model. The words never carry the key or the address."""
    if config.get("engine", "local") != "remote":
        model = (config.get("model") or "").strip() or "small"
        return _checked(True, f"Runs on this server with the {model[:60]} model")
    url = (config.get("remote_url") or "").strip()
    if not url:
        return _checked(False, "No service address", ("remote_url", NO_ADDRESS))
    key = (config.get("remote_key") or "").strip() or None
    base = url.rstrip("/").removesuffix("/audio/transcriptions")
    request = urllib.request.Request(base + "/models")
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", USER_AGENT)
    if key:
        request.add_unredirected_header("Authorization", f"Bearer {key}")  # not on redirects
    try:
        with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT) as response:
            answer = json.loads(response.read(MAX_ANSWER))
    except urllib.error.HTTPError as err:
        if err.code == 403 and err.headers and err.headers.get("X-Gluos-Refused"):
            return _checked(False, FENCED)  # Gluos's own 403: the plugin's network, not the key
        if err.code in (401, 403):
            if key:
                return _checked(False, "It does not take the key", ("remote_key", KEY_REFUSED))
            return _checked(False, "It asks for a key", ("remote_key", KEY_ASKED))
        if err.code in (404, 405):
            return _checked(False, "No service there", ("remote_url", NOTHING_THERE))
        return _checked(False, "The service answers with an error: try again in a while")
    except ValueError:  # an answer that is not JSON: a web page, not the service
        return _checked(False, "No service there", ("remote_url", NOTHING_THERE))
    except OSError:  # URLError and timeouts are OSErrors
        return _checked(False, "Nothing answers", ("remote_url", NOTHING_THERE))
    if not isinstance(answer, dict):
        return _checked(False, "No service there", ("remote_url", NOTHING_THERE))
    model = (config.get("remote_model") or "").strip() or "whisper-1"
    listed = [m.get("id") for m in answer.get("data") or [] if isinstance(m, dict)]
    if listed and model not in listed:
        return _checked(False, "It does not list the model", ("remote_model", NOT_LISTED))
    return _checked(True, "Connected")


def _checked(ok, says, problem=None):
    problems = [{"key": problem[0], "message": problem[1]}] if problem else []
    return {"parts": [{**CHECK_PART, "ok": ok, "says": says}], "problems": problems}


# --- words to expect and corrections, in the settings: the owner's and what corrections taught -


def vocabulary(ctx):
    """The words to expect (each once, case aside) and the ``{from casefolded: to}`` corrections
    of the settings; a later row for the same ``from`` wins."""
    unique = {}
    for word in ctx.config.get("words") or []:
        if isinstance(word, str) and word.strip():
            unique.setdefault(word.strip().casefold(), word.strip())
    corrections = {}
    for pair in ctx.config.get("corrections") or []:
        if (wrong := pair.get("from", "").strip()) and (right := pair.get("to", "").strip()):
            corrections[wrong.casefold()] = right
    return list(unique.values()), corrections


def corrector(corrections):
    """A ``text -> text`` that replaces each ``from`` as a whole word, any case, in one pass (a
    longer ``from`` first, so 'land israel' beats 'land')."""
    if not corrections:
        return lambda text: text
    froms = sorted(corrections, key=len, reverse=True)
    pattern = re.compile(
        r"(?<!\w)(?:" + "|".join(re.escape(f) for f in froms) + r")(?!\w)", re.IGNORECASE
    )
    return lambda text: pattern.sub(lambda m: corrections.get(m[0].casefold(), m[0]), text)


def learn(ctx, payload):
    """``on_transcript_corrected``: with ``learn``, add each pair's ``to`` to ``words`` (once, case
    aside) and the pair to the end of ``corrections`` in place of a row for the same ``from``;
    every other row stays as the owner left it. A list that does not change is not saved."""
    if not payload.get("learn"):
        return {"learned": 0}
    words = list(ctx.config.get("words") or [])
    corrections = list(ctx.config.get("corrections") or [])
    learned = 0
    for pair in payload.get("replaced") or []:
        wrong, right = (pair.get("from") or "").strip(), (pair.get("to") or "").strip()
        if not wrong or not right or wrong.casefold() == right.casefold():
            continue
        if right.casefold() not in {w.strip().casefold() for w in words if isinstance(w, str)}:
            words.append(right)
        key = wrong.casefold()
        corrections = [c for c in corrections if c.get("from", "").strip().casefold() != key]
        corrections.append({"from": wrong, "to": right})
        learned += 1
    try:
        if words != (ctx.config.get("words") or []):
            ctx.set_config("words", words)
        if corrections != (ctx.config.get("corrections") or []):
            ctx.set_config("corrections", corrections)
    except Exception:
        model = ctx.config.get("model")
        if model is None or model in MODELS:
            raise
        # every setting is checked on a save, and a model saved before 0.4.0 outside the choices
        # no longer fits: say what the owner can do rather than the checker's words
        raise TranscribeError(
            f"the correction was not saved: the local model {model!r} is not one of the Transcribe"
            " plugin's choices any more; pick one in its settings and add the correction again"
        ) from None
    return {"learned": learned}


# --- engines ------------------------------------------------------------------------------------


def pick_engine(config, words=()):
    """The ``(bytes, mime) -> (text, segments or None)`` function the config asks for. Raises
    ``TranscribeError``."""
    language = (config.get("language") or "").strip() or None
    if config.get("engine", "local") == "remote":
        url = (config.get("remote_url") or "").strip()
        if not url:
            raise TranscribeError(
                "the remote engine has no service address: add one, such as"
                " https://api.openai.com/v1, in the Transcribe plugin's settings"
            )
        key = (config.get("remote_key") or "").strip() or None
        model = (config.get("remote_model") or "").strip() or "whisper-1"
        return lambda data, mime: remote(url, key, model, language, words, data, mime)
    try:
        import faster_whisper
    except ImportError:
        raise TranscribeError(MISSING_LOCAL) from None
    model = (config.get("model") or "").strip() or "small"
    return lambda data, mime: local(faster_whisper, model, language, words, data)


def phrases(words, segments):
    """The phrases to keep from an engine's ``words`` and ``segments`` (each with ``start``, ``end``
    and ``word`` or ``text``): sentences cut at the words that end one when every word has its
    times, else the segments that have theirs, else None."""
    words = [w for w in words if isinstance(w.get("word"), str) and w["word"].strip()]
    if words and all(timed(w) for w in words):
        out, current = [], []
        for word in words:
            current.append(word)
            if word["word"].strip().rstrip(CLOSERS).endswith(SENTENCE_END) or word is words[-1]:
                text = " ".join(w["word"].strip() for w in current)
                out.append({"start": current[0]["start"], "end": current[-1]["end"], "text": text})
                current = []
        return ordered(out)
    kept = [
        {"start": s["start"], "end": s["end"], "text": " ".join(s["text"].split())}
        for s in segments
        if timed(s) and isinstance(s.get("text"), str) and s["text"].strip()
    ]
    return ordered(kept)


def timed(item):
    start, end = item.get("start"), item.get("end")
    return all(isinstance(t, int | float) and not isinstance(t, bool) for t in (start, end))


def ordered(segments):
    """The segments as the core keeps them (each ending after it starts, none starting before the
    one before it), or None when the engine's times cannot be."""
    if not segments:
        return None
    previous = 0
    for segment in segments:
        if segment["start"] < previous or segment["end"] < segment["start"]:
            return None
        previous = segment["start"]
    return segments


# --- local: faster-whisper ----------------------------------------------------------------------


def local(faster_whisper, model, language, words, data):
    """Transcribe on this machine's CPU. The loaded model is kept on the faster_whisper module,
    which outlives this file (the runtime loads ``handler.py`` afresh on every run)."""
    models = faster_whisper.__dict__.setdefault("_glueos_models", {})
    if model not in models:
        try:
            models[model] = faster_whisper.WhisperModel(model, device="cpu", compute_type="int8")
        except Exception as err:  # an unknown name, no network for the first download
            raise TranscribeError(
                f"the local model {model!r} could not be loaded ({type(err).__name__})"
            ) from None
    hints = {"hotwords": ", ".join(words), "initial_prompt": ", ".join(words)} if words else {}
    try:
        found, _info = models[model].transcribe(
            io.BytesIO(data), language=language, word_timestamps=True, **hints
        )
        found = list(found)
    except Exception as err:  # undecodable audio, mostly
        raise TranscribeError(
            f"the local engine could not read this recording ({type(err).__name__})"
        ) from None
    text = " ".join(s.text.strip() for s in found if s.text.strip())
    segments = [{"start": s.start, "end": s.end, "text": s.text} for s in found]
    times = [{"word": w.word, "start": w.start, "end": w.end} for s in found for w in s.words or []]
    return text, phrases(times, segments)


# --- remote: an OpenAI-compatible /audio/transcriptions -----------------------------------------


def endpoint(url):
    """``https://host/v1`` or the full ``.../audio/transcriptions`` address, as given."""
    url = url.rstrip("/")
    return url if url.endswith("/audio/transcriptions") else url + "/audio/transcriptions"


def multipart(fields, data, mime):
    """A ``multipart/form-data`` body of text ``fields`` (name, value pairs: a name may repeat) and
    the audio as ``file``."""
    boundary = uuid.uuid4().hex
    ext = EXTENSIONS.get(mime) or (mimetypes.guess_extension(mime) or ".webm").lstrip(".")
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields
    ]
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.{ext}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode()
    body = b"".join([*parts, head, data, f"\r\n--{boundary}--\r\n".encode()])
    return body, f"multipart/form-data; boundary={boundary}"


def remote(url, key, model, language, words, data, mime):
    """Ask for ``verbose_json`` with segment and word times; a service that refuses that format
    (400 or 422) is asked again for plain ``json``."""
    fields = [("model", model)]
    if language:
        fields.append(("language", language))
    if words:
        fields.append(("prompt", ", ".join(words)))
    verbose = [
        ("response_format", "verbose_json"),
        ("timestamp_granularities[]", "segment"),
        ("timestamp_granularities[]", "word"),
    ]
    try:
        answer = ask(url, key, [*fields, *verbose], data, mime)
    except Refused:
        answer = ask(url, key, [*fields, ("response_format", "json")], data, mime)
    text = answer.get("text")
    if not isinstance(text, str):
        raise TranscribeError("the speech-to-text service sent an answer without a text")
    segments = [s for s in answer.get("segments") or [] if isinstance(s, dict)]
    words = answer.get("words")
    if not isinstance(words, list):  # some services give each segment's own words only
        words = [w for s in segments for w in s.get("words") or []]
    words = [w for w in words if isinstance(w, dict)]
    return text.strip(), phrases(words, segments)


class Refused(Exception):
    """The service refused what was asked (400 or 422): maybe only the format."""


def ask(url, key, fields, data, mime):
    """POST the audio and ``fields``; the answer's JSON object. Raises ``Refused`` for a 400 or
    422, ``TranscribeError`` for anything else that fails."""
    body, content_type = multipart(fields, data, mime)
    request = urllib.request.Request(endpoint(url), data=body, method="POST")
    request.add_header("Content-Type", content_type)
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", USER_AGENT)
    if key:
        request.add_unredirected_header("Authorization", f"Bearer {key}")  # not on redirects
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            answer = response.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as err:
        if err.code in (400, 422) and ("response_format", "json") not in fields:
            raise Refused from None
        hint = {401: " (is the key right?)", 403: " (is the key right?)",
                404: " (is the address right? it should end in /v1)",
                413: " (the recording is too long for it)"}.get(err.code, "")  # fmt: skip
        raise TranscribeError(f"the speech-to-text service answered {err.code}{hint}") from None
    except (OSError, ValueError):  # URLError and timeouts are OSErrors
        raise TranscribeError(
            "the speech-to-text service could not be reached or did not answer"
        ) from None
    if len(answer) > MAX_ANSWER:
        raise TranscribeError("the speech-to-text service sent an answer too large to read")
    try:
        parsed = json.loads(answer)
    except ValueError:
        parsed = None
    return parsed if isinstance(parsed, dict) else {}
