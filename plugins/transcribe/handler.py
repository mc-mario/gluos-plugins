"""Write down each voice capture: speech-to-text on ``on_ingest`` audio. No model calls of GlueOS.

Runs in the background worker after the capture is saved, never in the capture request. For each
audio attachment of the capture it reads the bytes (``objects:read``), hands them to the engine the
config picks and stores the text with ``ctx.write_transcript`` (``attachments:write_transcript``),
which makes the note searchable by what was said.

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
never quote the key or the service's address. Nothing is retried: the next capture is the retry.
"""

import io
import json
import mimetypes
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
MISSING_LOCAL = (
    "the local engine is not installed: install faster-whisper on the server"
    " (uv sync --extra transcribe, or build the image with EXTRAS=transcribe),"
    " or set the engine to remote"
)


class TranscribeError(Exception):
    """A transcription that cannot be done; the message is for the owner, in plain words."""

    for_owner = True  # the plugin's page in Settings shows it (#525)


def handle(ctx, trigger, payload):
    audio = [a for a in payload.get("attachments", []) if a.get("kind") == "audio"]
    if not audio:
        return {"transcribed": 0}
    engine = pick_engine(ctx.config)  # before reading any bytes: a missing engine says so at once
    done = 0
    for attachment in audio:
        data, mime = ctx.read_attachment(attachment["id"])
        ctx.write_transcript(attachment["id"], engine(data, mime or "audio/webm"))
        done += 1
    return {"transcribed": done}


def pick_engine(config):
    """The ``(bytes, mime) -> text`` function the config asks for. Raises ``TranscribeError``."""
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
        return lambda data, mime: remote(url, key, model, language, data, mime)
    try:
        import faster_whisper
    except ImportError:
        raise TranscribeError(MISSING_LOCAL) from None
    model = (config.get("model") or "").strip() or "small"
    return lambda data, mime: local(faster_whisper, model, language, data)


# --- local: faster-whisper ----------------------------------------------------------------------


def local(faster_whisper, model, language, data):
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
    try:
        segments, _info = models[model].transcribe(io.BytesIO(data), language=language)
        return " ".join(s.text.strip() for s in segments if s.text.strip())
    except Exception as err:  # undecodable audio, mostly
        raise TranscribeError(
            f"the local engine could not read this recording ({type(err).__name__})"
        ) from None


# --- remote: an OpenAI-compatible /audio/transcriptions -----------------------------------------


def endpoint(url):
    """``https://host/v1`` or the full ``.../audio/transcriptions`` address, as given."""
    url = url.rstrip("/")
    return url if url.endswith("/audio/transcriptions") else url + "/audio/transcriptions"


def multipart(fields, data, mime):
    """A ``multipart/form-data`` body of text ``fields`` and the audio as ``file``."""
    boundary = uuid.uuid4().hex
    ext = EXTENSIONS.get(mime) or (mimetypes.guess_extension(mime) or ".webm").lstrip(".")
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.{ext}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode()
    body = b"".join([*parts, head, data, f"\r\n--{boundary}--\r\n".encode()])
    return body, f"multipart/form-data; boundary={boundary}"


def remote(url, key, model, language, data, mime):
    fields = {"model": model, "response_format": "json"}
    if language:
        fields["language"] = language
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
        text = json.loads(answer).get("text")
    except (ValueError, AttributeError):
        text = None
    if not isinstance(text, str):
        raise TranscribeError("the speech-to-text service sent an answer without a text")
    return text.strip()
