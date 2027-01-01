"""One photo a day from an Immich album on the glance, kept in the plugin's files. No model calls.

Immich's API (https://api.immich.app, spec ``open-api/immich-openapi-specs.json`` in
immich-app/immich): the key goes in the ``x-api-key`` header; ``POST /api/search/metadata`` with
``albumIds`` and ``type: IMAGE`` lists an album's photos a page at a time (``asset.read``, and
``album.read`` for the album filter); ``GET /api/assets/<id>/thumbnail?size=preview`` is the
reduced rendition a browser shows (JPEG, 1440 px by default; WebP if the server is set so),
needing ``asset.view``. ``GET /api/albums`` lists the albums the key reads, the owner's and those
shared with them (``album.read``): the plugin's page offers them as the choices of ``album_id``, and
its check asks it once to say whether the address, the key and the album work (PST.12).

The key is sent only to the configured address and never follows a redirect, and it never reaches
a card, a record, a file name or an error message. An error names the step that failed and quotes
Immich's own ``message`` when it sent one (like "Missing required permission: album.read"); a 403
without one comes from something in front of Immich, so the plugin sends its own ``User-Agent``
(some proxies and Cloudflare refuse urllib's default). Clients load the stored copy from this
server. Any failure raises before anything is written, so the runtime marks ``source_health``
degraded and the card already shown stays until its own midnight.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, time, timedelta

PLUGIN_ID = "immich-daily-photo"
SURFACE_ID = f"plugin:{PLUGIN_ID}:today"
STATE = "state"
STATE_ID = f"{PLUGIN_ID}:state"
TIMEOUT_SECONDS = 10
USER_AGENT = f"GlueOS-{PLUGIN_ID}/0.1.1"
PAGE_TIMEOUT_SECONDS = 8  # the page's check and choices: the server gives them 15 seconds
SEARCH_STEP = "album search (POST /api/search/metadata)"
PREVIEW_STEP = "photo preview (GET /api/assets/<id>/thumbnail)"
MAX_ERROR_BODY = 4096
PAGE_SIZE = 250
MAX_PAGES = 20  # the first 5,000 photos of an album are enough to pick from
MAX_PAGE_BODY = 4 * 1024 * 1024
MAX_PHOTO = 5 * 1024 * 1024  # the plugin file limit
UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")  # fmt: skip
# Fetching again is upkeep, not the card's call to action: an icon in its header (#426).
REFRESH = {"event": {"name": f"{PLUGIN_ID}.refresh"}}
UNSET_CARD = [
    {"id": "root", "component": "Column", "children": ["photo"]},
    {
        "id": "photo",
        "component": "GlanceCard",
        "title": "Choose an Immich album",
        "body": "Add your Immich address, the album and an API key in Settings, under Plugins, "
        "to see one of its photos here each morning.",
    },
]


class ImmichProblem(Exception):
    """What the owner reads on the plugin's page when the choices cannot be read; never the key
    or the address."""

    for_owner = True


def handle(ctx, trigger, payload):
    if trigger["type"] == "check":
        return check(ctx.config)
    if trigger["type"] == "options":
        return options(ctx.config, payload.get("query") or "")
    source = read_source(ctx.config)
    if source is None:  # not set up yet: no network call, one quiet card that says what to do
        ctx.publish_surface("glance", UNSET_CARD, surface_id=SURFACE_ID)
        return {"configured": False}
    zone = ctx.policy.timezone
    today = ctx.at.astimezone(zone).date()
    ends = datetime.combine(today + timedelta(days=1), time(), zone)
    expires_at = ends.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    result = {"configured": True, "date": today.isoformat()}
    state = load_state(ctx)
    kept = state and (state["source"], state["date"]) == (source["id"], today.isoformat())
    if kept and state["photo"]:  # today's photo is already here: show it again, download nothing
        publish(ctx, card(state["photo"], today), expires_at)
        return {**result, "photo": state["photo"]["asset_id"], "downloaded": False}
    files = state["files"] if state else []

    photos = list_album(source)
    chosen = choose(photos, today)
    if chosen is None:  # an empty album is not a failure: no card until it has a photo
        ctx.remove_surface(SURFACE_ID)
        for name in files:
            ctx.delete_file(name)
        save_state(ctx, source, today, None, [])
        return {**result, "photo": None}
    data, mime = fetch_preview(source, chosen["asset_id"])

    # all outside I/O worked: note the new file first, so a crash below cannot orphan it. A new
    # name per day and photo, since an open page does not reload an image whose address is the same
    name = f"photo-{today.isoformat()}-{chosen['asset_id'][:8]}"
    save_state(ctx, source, today, None, sorted({*files, name}))
    photo = {**chosen, "url": ctx.put_file(name, data, mime)}
    publish(ctx, card(photo, today), expires_at)
    for old in files:
        if old != name:
            ctx.delete_file(old)
    save_state(ctx, source, today, photo, [name])
    return {**result, "photo": photo["asset_id"], "downloaded": True}


def read_source(config):
    """The checked address, album and key, ``None`` when none is set; a half-set or wrong config
    raises without quoting the key (a config saved before the manifest changed is not rechecked)."""
    keys = ("base_url", "album_id", "api_key")
    if not any(config.get(k) not in (None, "") for k in keys):
        return None
    base = config.get("base_url")
    if not isinstance(base, str) or len(base) > 500:
        raise ValueError("config base_url must be the Immich address, like https://photos.example")
    base = base.strip().rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise ValueError("config base_url must be the Immich address, like https://photos.example")
    if parts.query or parts.fragment:
        raise ValueError("config base_url must not carry a query or a fragment")
    album = config.get("album_id")
    if not isinstance(album, str) or not UUID.fullmatch(album.strip()):
        raise ValueError("config album_id must be the album's id from its Immich address")
    key = config.get("api_key")
    if not isinstance(key, str) or not 0 < len(key.strip()) <= 200 or not key.strip().isprintable():
        raise ValueError("config api_key must be set to an Immich API key")
    album = album.strip().lower()
    return {"base_url": base, "album_id": album, "api_key": key.strip(), "id": f"{base} {album}"}


def check(config):
    """One part, ``immich`` (the group's state): one ``GET /api/albums`` says whether the address
    answers as Immich, the key is taken and the album chosen is one it can read."""

    def said(ok, says, key=None, message=None):
        part = {"id": "immich", "title": "Immich", "ok": ok, "says": says[:200]}
        return {"parts": [part], "problems": [{"key": key, "message": message}] if key else []}

    try:
        albums = list_albums(config)
    except Refused as refused:
        return said(False, refused.says, refused.key, refused.message)
    count = "one album" if len(albums) == 1 else f"{len(albums)} albums"
    album = str(config.get("album_id") or "").strip().lower()
    chosen = next((a for a in albums if a["id"] == album), None)
    if chosen is None:
        return said(False, f"Connected, but the album chosen is not among the {count} it sees",
                    "album_id", "This album does not exist or the key cannot read it: choose one"
                    " from the list.")  # fmt: skip
    return said(True, f"Connected, {count}. {chosen['name']} has {photos(chosen['count'])}")


def options(config, query):
    """The albums the key reads whose name holds the words typed, as choices of ``album_id``."""
    try:
        albums = list_albums(config)
    except Refused as refused:
        raise ImmichProblem(refused.message or refused.says) from None
    words = query.strip().casefold()
    found = [{"value": a["id"], "label": a["name"][:120], "detail": photos(a["count"])}
             for a in albums if words in a["name"].casefold()]  # fmt: skip
    return {"options": found[:200], "more": len(found) > 200}


def photos(count):
    return "one photo" if count == 1 else f"{count} photos"


class Refused(Exception):
    """Why the albums could not be read: ``says`` for the check's part, and the setting at fault
    with what to do, when one is."""

    def __init__(self, says, key=None, message=None):
        super().__init__(says)
        self.says, self.key, self.message = says, key, message


ADDRESS = (
    "Nothing answered at this address: check it, with http or https and the port if it has one."
)


def list_albums(config):
    """``[{"id", "name", "count"}]`` of ``GET /api/albums``; :class:`Refused` saying which setting
    is at fault. The address and key are read as :func:`read_source` reads them."""
    base = str(config.get("base_url") or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise Refused(
            "Give the address you open Immich at",
            "base_url",
            "Give the address you open Immich at, like https://photos.example.com.",
        )
    key = str(config.get("api_key") or "").strip()
    if not key or len(key) > 200 or not key.isprintable():
        raise Refused(
            "Give an Immich API key",
            "api_key",
            "Make an API key in Immich, under Account settings, API keys.",
        )
    request = urllib.request.Request(
        base + "/api/albums", headers={"Accept": "application/json", "User-Agent": USER_AGENT}
    )
    request.add_unredirected_header("x-api-key", key)  # never sent on a redirect
    try:
        with urllib.request.urlopen(request, timeout=PAGE_TIMEOUT_SECONDS) as response:
            moved = not same_site(response.geturl(), base)
            body = b"" if moved else response.read(MAX_PAGE_BODY + 1)
    except urllib.error.HTTPError as error:
        raise _refused(error, key) from None
    except (urllib.error.URLError, OSError, ValueError):  # timeouts, DNS, refused connections
        raise Refused("Nothing answers at this address", "base_url", ADDRESS) from None
    if moved:
        raise Refused(
            "This address sends elsewhere",
            "base_url",
            "This address sends to another one: give the one Immich answers at.",
        )
    try:
        rows = json.loads(body) if len(body) <= MAX_PAGE_BODY else None
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        raise Refused(
            "This address answers, but not as Immich",
            "base_url",
            "This address does not answer as Immich: check it.",
        )
    found = []
    for row in rows:
        if not isinstance(row, dict) or not UUID.fullmatch(str(row.get("id") or "")):
            continue
        name = " ".join(str(row.get("albumName") or "").split()) or "Untitled album"
        count = row.get("assetCount")
        count = count if isinstance(count, int) and not isinstance(count, bool) else 0
        found.append({"id": row["id"].lower(), "name": name, "count": max(count, 0)})
    return found


def _refused(error, key):
    """:class:`Refused` of an HTTP error of ``GET /api/albums``: Immich's own reason when it sent
    one, never the key."""
    try:
        found = json.loads(error.read(MAX_ERROR_BODY + 1)[:MAX_ERROR_BODY])
    except Exception:  # noqa: BLE001 - no body, a cut-off one or HTML: not Immich's own answer
        found = None
    message = found.get("message") if isinstance(found, dict) else None
    reason = " ".join(message.split())[:120] if isinstance(message, str) else ""
    reason = "" if key in reason else reason
    if error.code == 401 and found is not None:
        return Refused("Immich did not take the key", "api_key",
                       "Immich did not take this key: make a new one under Account settings, API"
                       " keys.")  # fmt: skip
    if error.code == 403 and reason:
        return Refused("The key lacks a permission", "api_key",
                       f"Immich says: {reason}. Give the key album.read, asset.read and"
                       " asset.view.")  # fmt: skip
    if found is None and error.code in (403, 404, 405):  # not Immich's JSON: not Immich at all
        return Refused(
            "This address answers, but not as Immich",
            "base_url",
            "This address does not answer as Immich: check it.",
        )
    return Refused(f"Immich answered HTTP {error.code}" + (f": {reason}" if reason else ""))


def list_album(source):
    """The album's still photos as ``{"asset_id", "taken", "description"}``; raises on any failure
    or on an answer that is not shaped like Immich's. Odd single assets are skipped."""
    photos, page = [], 1
    for _ in range(MAX_PAGES):
        query = {"albumIds": [source["album_id"]], "type": "IMAGE", "withExif": True,
                 "size": PAGE_SIZE, "page": page}  # fmt: skip
        body = call(source, SEARCH_STEP, "/api/search/metadata", "application/json",
                    MAX_PAGE_BODY, query)  # fmt: skip
        data = json.loads(body)
        assets = data.get("assets") if isinstance(data, dict) else None
        items = assets.get("items") if isinstance(assets, dict) else None
        if not isinstance(items, list):
            raise ValueError("Immich's answer has no list of photos")
        photos.extend(p for p in map(read_asset, items) if p is not None)
        following = assets.get("nextPage")
        if following is None:
            break
        if not (isinstance(following, str) and following.isdigit()) or int(following) <= page:
            raise ValueError("Immich's answer has an odd next page")
        page = int(following)
    return photos


def read_asset(item):
    """One still, visible photo, or ``None`` for anything else (a video, a trashed or hidden one,
    an unexpected shape)."""
    if not isinstance(item, dict) or item.get("type") != "IMAGE":
        return None
    if item.get("isTrashed") is True or item.get("visibility") in ("hidden", "locked"):
        return None
    asset_id, taken = item.get("id"), item.get("localDateTime")  # the date where it was taken
    if not isinstance(asset_id, str) or not UUID.fullmatch(asset_id):
        return None
    if not isinstance(taken, str) or not DAY.match(taken):
        return None
    try:
        day = date.fromisoformat(taken[:10])
    except ValueError:
        return None
    exif = item.get("exifInfo")
    text = exif.get("description") if isinstance(exif, dict) else None
    text = " ".join(text.split())[:500] if isinstance(text, str) else ""
    return {"asset_id": asset_id.lower(), "taken": day.isoformat(), "description": text or None}


def choose(photos, today):
    """A photo taken on today's month and day in an earlier year if there is one, else any; the
    same one all day, and a different one the next day when the album has more than one."""
    if not photos:
        return None
    photos = sorted(photos, key=lambda p: (p["taken"], p["asset_id"]))
    day = today.isoformat()
    pool = [p for p in photos if p["taken"][5:] == day[5:] and p["taken"] < day] or photos
    return pool[today.toordinal() % len(pool)]


def fetch_preview(source, asset_id):
    """The preview rendition's bytes and image type; raises unless it is a browser image within
    the plugin file limit (an original can be HEIC, RAW or far larger)."""
    path = f"/api/assets/{asset_id}/thumbnail?size=preview"
    data = call(source, PREVIEW_STEP, path, "image/webp, image/jpeg, image/*;q=0.8", MAX_PHOTO)
    mime = image_type(data)
    if mime is None:
        raise ValueError("Immich's photo preview is not a JPEG, PNG, GIF, WebP or AVIF image")
    return data, mime


def call(source, step, path, accept, limit, body=None):
    """The body of one request to the configured Immich; raises, naming ``step``, on a timeout, a
    non-200 answer, a redirect elsewhere or a body over ``limit`` bytes (never read past it)."""
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    request = urllib.request.Request(source["base_url"] + path, data=body, headers=headers)
    request.add_unredirected_header("x-api-key", source["api_key"])  # never sent on a redirect
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise RuntimeError(f"Immich {step} answered HTTP {response.status}")
            if not same_site(response.geturl(), source["base_url"]):
                raise RuntimeError(f"Immich {step} redirected to another address")
            size = response.headers.get("Content-Length")
            if size and size.isdigit() and int(size) > limit:
                raise ValueError(f"Immich {step} answer is larger than {limit // 2**20} MB")
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        raise RuntimeError(refusal(step, error, source["api_key"])) from None
    except (urllib.error.URLError, OSError) as error:  # timeouts, DNS, refused connections
        reason = getattr(error, "reason", None) or error
        raise RuntimeError(f"Immich {step} failed: {type(reason).__name__}") from None
    if len(data) > limit:
        raise ValueError(f"Immich {step} answer is larger than {limit // 2**20} MB")
    if not data:
        raise ValueError(f"Immich {step} answer is empty")
    return data


def refusal(step, error, key):
    """What an HTTP error says: the step, the status and Immich's own ``message`` if the body is
    Immich's JSON error; never the key, the URL or the rest of the body."""
    said = f"Immich {step} answered HTTP {error.code}"
    try:
        found = json.loads(error.read(MAX_ERROR_BODY + 1)[:MAX_ERROR_BODY])
    except Exception:  # noqa: BLE001 - no body, a cut-off one or HTML: not Immich's own answer
        found = None
    message = found.get("message") if isinstance(found, dict) else None
    if isinstance(message, list):  # validation errors come as a list of strings
        message = "; ".join(m for m in message if isinstance(m, str))
    if isinstance(message, str) and message.strip():
        text = " ".join(message.split())[:200]
        return f"{said}: {text}" if key not in text else said
    if error.code == 403:
        return f"{said} without Immich's own error, so a proxy in front of Immich likely refused it"
    return said


def same_site(url, base):
    a, b = urllib.parse.urlsplit(url), urllib.parse.urlsplit(base)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


def image_type(data):
    """The browser image type the bytes start with, ``None`` for anything else (HEIC included)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


def card(photo, today):
    taken = date.fromisoformat(photo["taken"])
    when = f"{taken.day} {MONTHS[taken.month - 1]} {taken.year}"
    years = today.year - taken.year
    if (taken.month, taken.day) == (today.month, today.day) and years > 0:
        caption = f"On this day {years} year{'' if years == 1 else 's'} ago · {when}"
    else:
        caption = f"Photo of the day · {when}"
    described = photo["description"] or f"A photo from your Immich album, taken on {when}."
    return [
        {"id": "root", "component": "Column", "children": ["photo"]},
        {
            "id": "photo",
            "component": "Image",
            "url": photo["url"],
            "description": described,
            "caption": caption,
            "fit": "cover",
            "refresh": REFRESH,
        },
    ]


def publish(ctx, components, expires_at):
    ctx.publish_surface("glance", components, surface_id=SURFACE_ID, expires_at=expires_at)


def load_state(ctx):
    found = ctx.query_records(STATE, limit=1)
    return found[0].data if found else None


def save_state(ctx, source, today, photo, files):
    data = {"source": source["id"], "date": today.isoformat(), "photo": photo, "files": files}
    ctx.put_record(STATE, data, record_id=STATE_ID)
