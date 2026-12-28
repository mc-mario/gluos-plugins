"""Un banner de Unsplash cada día, sin clave de API ni atribución.

Cada mañana pide una foto horizontal al azar a la API web de unsplash.com
(GET /napi/photos/random?orientation=landscape, la misma que usa su propia
página, sin clave) y baja su versión regular del CDN de Unsplash. La copia en
los archivos del plugin y anota en su historial la fecha, el enlace de la foto
en unsplash.com y la copia local, para poder pedirle al asistente el enlace o
la copia de cualquiera de las últimas fotos (tool recent_photos). Si Unsplash
no responde, usa picsum.photos y lo apunta como origen.

No se manda ninguna clave, así que una redirección del CDN es válida. Un fallo
sube antes de escribir nada: el bloque conserva la foto ya mostrada y la salud
del plugin queda marcada como degradada.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, time, timedelta

PLUGIN_ID = "daily-unsplash-banner"
SURFACE_ID = f"plugin:{PLUGIN_ID}:banner"
HISTORY = "history"
HISTORY_ID = f"{PLUGIN_ID}:history"
DEFAULT_KEEP = 14
MAX_KEEP = 50
TIMEOUT_SECONDS = 15
USER_AGENT = f"GlueOS-{PLUGIN_ID}/0.1"
MAX_JSON = 2 * 1024 * 1024
MAX_IMAGE = 5 * 1024 * 1024  # the plugin file limit
CRON_TIME = time(7, 35)
NAPI_STEP = "foto al azar (GET /napi/photos/random)"
IMAGE_STEP = "descarga de la foto"
NAPI_URL = "https://unsplash.com/napi/photos/random?orientation=landscape&count=1"
PICSUM_URL = "https://picsum.photos/seed/{seed}/1600/900"


def handle(ctx, trigger, payload):
    if trigger["type"] == "tool":
        return list_recent(ctx, payload or {})
    zone = ctx.policy.timezone
    today = ctx.at.astimezone(zone).date()
    keep = read_keep(ctx.config)
    photos = load(ctx)
    todays = [p for p in photos if p["date"] == today.isoformat()]
    if todays and trigger["type"] == "cron":
        # la foto de hoy ya está: se vuelve a publicar y no se baja nada
        publish(ctx, card(todays[0]), expires(zone, today))
        return {"date": today.isoformat(), "source": todays[0]["source"], "fresh": False}

    photo = fetch_daily(today, read_query(ctx.config))
    name = file_name(today, photo.get("id") or "foto")
    entry = {
        "date": today.isoformat(),
        "id": photo.get("id") or "",
        "page": photo.get("page"),
        "image_url": photo.get("image_url"),
        "source": photo["source"],
        "alt": photo.get("alt"),
        "file": name,
        "file_url": ctx.put_file(name, photo["data"], photo["mime"]),
    }
    old_files = [p["file"] for p in photos]
    photos = [p for p in photos if p["date"] != entry["date"]]
    photos.insert(0, entry)
    photos = photos[:keep]
    ctx.put_record(HISTORY, {"photos": photos}, record_id=HISTORY_ID)
    kept = {p["file"] for p in photos}
    for old in old_files:
        if old not in kept:
            ctx.delete_file(old)
    publish(ctx, card(entry), expires(zone, today))
    return {
        "date": entry["date"],
        "source": entry["source"],
        "fresh": True,
        "unsplash_error": photo.get("unsplash_error"),
    }


def napi_url(query):
    """La URL de la API web de Unsplash, con el tema pedido cuando hay uno."""
    if not query:
        return NAPI_URL
    return NAPI_URL + "&query=" + urllib.parse.quote(query)


def read_query(config):
    """El tema pedido para las fotos, limpio y recortado; sin tema, al azar."""
    value = config.get("query", "")
    return value.strip().lower()[:100] if isinstance(value, str) else ""


def read_keep(config):
    value = config.get("keep_limit", DEFAULT_KEEP)
    if not isinstance(value, int) or isinstance(value, bool):
        return DEFAULT_KEEP
    return max(1, min(value, MAX_KEEP))


def load(ctx):
    found = ctx.query_records(HISTORY, limit=1)
    data = found[0].data if found else None
    return data["photos"] if isinstance(data, dict) and isinstance(data.get("photos"), list) else []


def fetch_daily(today, query=""):
    """Los bytes y el tipo de una foto horizontal al azar, más sus enlaces.

    Primero Unsplash (la API web de su página, sin clave); si falla, picsum
    como respaldo, apuntando el error de Unsplash en el resultado.
    """
    try:
        items = fetch_json(napi_url(query))
        photo = next((p for p in items if isinstance(p, dict) and read_photo(p)), None)
        if photo is None:
            raise ValueError("Unsplash no trajo ninguna foto utilizable")
        found = read_photo(photo)
        data, mime = fetch_image(found["image_url"])
        return {**found, "data": data, "mime": mime, "source": "unsplash"}
    except (RuntimeError, ValueError, KeyError) as error:
        fallback = {
            "id": "",
            "page": None,
            "image_url": PICSUM_URL.format(seed=today.isoformat()),
            "alt": None,
            "unsplash_error": " ".join(str(error).split())[:200],
        }
        data, mime = fetch_image(fallback["image_url"])
        return {**fallback, "data": data, "mime": mime, "source": "picsum"}


def read_photo(item):
    """``{"id", "page", "image_url", "alt"}`` de una foto de Unsplash, o ``None``."""
    ident = item.get("id")
    urls = item.get("urls") if isinstance(item.get("urls"), dict) else {}
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    image_url = urls.get("regular")
    page = links.get("html")
    if not (isinstance(ident, str) and ident and isinstance(image_url, str) and
            isinstance(page, str)):  # fmt: skip
        return None
    if not (image_url.startswith("https://") and page.startswith("https://unsplash.com/")):
        return None
    alt = item.get("alt_description") or item.get("description")
    alt = " ".join(alt.split())[:300] if isinstance(alt, str) else None
    return {"id": ident[:64], "page": page[:200], "image_url": image_url[:500], "alt": alt}


def fetch_json(url):
    """La lista que responde la API web de Unsplash; sube si no es una lista."""
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})  # fmt: skip
    data = read(request, NAPI_STEP, MAX_JSON)
    items = json.loads(data)
    if not isinstance(items, list):
        raise ValueError(f"Unsplash {NAPI_STEP} no devolvió una lista")
    return items


def fetch_image(url):
    """Los bytes de la foto y su tipo; sube si no es una imagen de navegador."""
    request = urllib.request.Request(
        url, headers={"Accept": "image/*;q=0.8", "User-Agent": USER_AGENT})  # fmt: skip
    data = read(request, IMAGE_STEP, MAX_IMAGE)
    mime = image_type(data)
    if mime is None:
        raise ValueError(f"{IMAGE_STEP}: no es una imagen JPEG, PNG, GIF, WebP o AVIF")
    return data, mime


def read(request, step, limit):
    """El cuerpo de una petición; sube, nombrando ``step``, si se corta, si no es
    HTTP 200 o si pasa de ``limit`` bytes (nunca se lee más allá)."""
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise RuntimeError(f"{step}: HTTP {response.status}")
            if not response.geturl().startswith("https://"):
                raise RuntimeError(f"{step}: redirigió fuera de https")
            data = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{step}: HTTP {error.code}") from None
    except (urllib.error.URLError, OSError) as error:
        reason = getattr(error, "reason", None) or error
        raise RuntimeError(f"{step} falló: {type(reason).__name__}") from None
    if len(data) > limit:
        raise ValueError(f"{step}: respuesta mayor de {limit // 2**20} MB")
    if not data:
        raise ValueError(f"{step}: respuesta vacía")
    return data


def image_type(data):
    """El tipo de imagen que los bytes empiezan a ser, ``None`` para lo demás."""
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


def file_name(today, ident):
    name = f"banner-{today.isoformat()}-{re.sub(r'[^a-z0-9]', '', ident.lower())[:8]}"
    return re.sub(r"[^a-z0-9_-]", "", name)[:63]


def card(entry):
    """La tarjeta del bloque: solo la foto, sin fecha ni atribución."""
    return [
        {"id": "root", "component": "Column", "children": ["banner"]},
        {
            "id": "banner",
            "component": "Image",
            "url": entry["file_url"],
            "description": entry["alt"] or "Una foto horizontal al azar de Unsplash.",
            "fit": "cover",
        },
    ]


def publish(ctx, components, expires_at):
    ctx.publish_surface("glance", components, surface_id=SURFACE_ID, expires_at=expires_at)


def expires(zone, today):
    """La foto se queda hasta el cron de mañana, para que el bloque no amanezca vacío."""
    ends = datetime.combine(today + timedelta(days=1), CRON_TIME, zone)
    return ends.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def list_recent(ctx, payload):
    """Las últimas fotos guardadas, la más nueva primero; el enlace cuando la foto
    vino de Unsplash, y la copia local siempre."""
    limit = payload.get("limit")
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else DEFAULT_KEEP
    limit = max(1, min(limit, MAX_KEEP))
    items = [
        {
            "date": p["date"],
            "source": p["source"],
            "link": p.get("page") or p.get("image_url"),
            "image": p.get("file_url"),
        }
        for p in load(ctx)[:limit]
    ]
    return {
        "done": f"Historial leído: {len(items)} foto{'' if len(items) == 1 else 's'}.",
        "items": items,
    }
