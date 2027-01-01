"""Tandoor en Gluos: recetas y menú semanal. Ninguna llamada a un modelo.

Conecta con la instancia de Tandoor del dueño (la aplicación de recetas de su localhost) y le da
al asistente las herramientas: ``status`` (si Tandoor responde y qué tipos de comida tiene),
``find_recipes`` (buscar recetas), ``week_plan`` (leer el menú de unos días), ``create_recipe``
(crear una receta), ``update_recipe`` (corregir una receta), ``set_recipe_image`` (poner una
foto adjunta a una receta) y ``plan_meal``
(poner una receta en el menú de un día). El bloque de inicio
«Menú de la semana» se vuelve a dibujar cada mañana y después de cada cambio; sin nada planificado
esa semana se quita de Home, y acaba el lunes a las 00:00, para que un Tandoor que no responde no
deje en Home el menú de la semana pasada.

API de Tandoor (Django REST Framework):

- Cabecera ``Authorization: Token <token>`` (el token de API del perfil de Tandoor),
  ``Authorization: Bearer <token>`` (un token OAuth2) o ``X-Session-Token: <token>`` (el
  token de sesión de allauth). El plugin las prueba en ese orden y usa la que Tandoor acepta.
- Las peticiones llevan un User-Agent de navegador: un Tandoor detrás de Cloudflare bloquea
  el de Python (Error 1010: Access denied) y la petición no llega a Tandoor.
  Los ajustes del plugin son ``base_url`` y ``api_token``. El token no se pone nunca en una
  respuesta, un registro ni un error.
- ``GET /api/recipe/?query=<texto>&page_size=<n>`` devuelve las recetas (``{count, results}`` o
  una lista según la versión).
- ``POST /api/recipe/`` crea una receta con ``name``, ``description``, ``servings`` y ``steps``
  (``instruction`` e ``ingredients``, con ``note``/``original_text``). ``steps`` y los
  ``ingredients`` de cada paso son obligatorios aunque vayan vacíos (``StepSerializer``); después
  se lee la receta creada para contar lo que Tandoor guardó de verdad.
- ``GET /api/meal-plan/date/<from>/<to>/`` (o ``/api/meal-plan/?from_date=&to_date=``, o las
  mismas con ``/api/mealplan``): el menú del periodo. El camino y la forma del cuerpo que
  Tandoor acepta se recuerdan en un registro, para no probar dos veces.
- ``POST /api/meal-plan/``: una comida del menú (``date``, ``meal_type``, ``recipe``).
- ``PUT /api/recipe/<id>/image/`` (multipart, campo ``image``): la foto de la receta. Tandoor
  abre el cuerpo con Pillow y solo guarda JPEG, PNG, WebP o GIF de hasta 15 megapíxeles, digan lo
  que digan el nombre del archivo o su tipo (``cookbook/helper/image_processing.py``); lo demás
  lo rechaza con «Unsupported image type.», así que el plugin lo mira antes de mandarlo.

Solo ``create_recipe``, ``update_recipe``, ``set_recipe_image`` y ``plan_meal`` cambian algo fuera
de Gluos, así que solo ellos preguntan antes a ``ctx.gate`` por ``tandoor_recipe``; las lecturas
funcionan con ese permiso como esté. Un problema que solo el dueño puede arreglar (la dirección, el
token, Tandoor apagado) se levanta con palabras suyas.
"""

import base64
import contextlib
import json
import re
import secrets
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, time, timedelta

PLUGIN = "tandoor"
CLASS = "tandoor_recipe"
TIMEOUT_SECONDS = 15
CHECK_TIMEOUT = 6  # la comprobación de los ajustes: una llamada, lejos de los 15 s del servidor
MAX_ANSWER = 4_000_000  # una semana de menú son unos KB; una página de recetas, cientos
MAX_SAID = 300  # caracteres de la queja de Tandoor que caben en un mensaje
READS = ("status", "find_recipes", "week_plan")  # lo demás cambia Tandoor: pregunta al permiso
MEALPLAN_PATHS = ("/api/meal-plan", "/api/mealplan")
MEALTYPE_PATHS = ("/api/meal-type", "/api/mealtype")
API_RECORD = f"{PLUGIN}:api"
PLAIN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
MAX_PIXELS = 15_000_000  # Tandoor's handle_image refuses a larger picture
UNSUPPORTED = "Unsupported image type."
WEEKDAYS = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)  # fmt: skip
UNREACHABLE = (
    "No se pudo llegar a Tandoor. Comprueba su dirección en los ajustes del plugin "
    "y que esté en marcha."
)
LATE = "Tandoor no respondió a tiempo. Comprueba que está en marcha."
MISSING = "Faltan la dirección o el token de Tandoor en los ajustes del plugin."
NOT_TANDOOR = "En esa dirección no responde Tandoor: revisa la dirección en los ajustes del plugin."
FENCED = "Gluos no deja al plugin llegar a Tandoor: permite tu red en la página del plugin."


class TandoorProblem(RuntimeError):
    """Algo que solo el dueño puede arreglar, o una respuesta que no se entiende."""

    for_owner = True


class Fenced(TandoorProblem):
    """Gluos no deja al plugin llegar a la dirección (su 403 lleva ``X-Gluos-Refused``): es el
    permiso de red del plugin, no la dirección ni el token."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Nunca sigue una redirección: llevaría el token a otra dirección."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def handle(ctx, trigger, payload):
    where = trigger["type"]
    if where == "check":  # la página de ajustes, con lo escrito o lo guardado: solo lee
        return check(ctx)
    if where == "cron":
        return keep_week(ctx)
    if where == "tool":
        return called(ctx, trigger.get("name"), payload or {})
    return None


# --- las herramientas del asistente ---


def called(ctx, tool, payload):
    if tool not in READS:
        refused = refused_by_gate(ctx, tool, payload)
        if refused is not None:
            return refused
    config = read_config(ctx.config)
    if tool == "status":
        return status(ctx, config)
    if tool == "find_recipes":
        return find_recipes(config, payload)
    if tool == "week_plan":
        return week_plan(ctx, config, payload)
    if tool == "create_recipe":
        return create_recipe(ctx, config, payload)
    if tool == "update_recipe":
        return update_recipe(ctx, config, payload)
    if tool == "set_recipe_image":
        return set_recipe_image(ctx, config, payload)
    if tool == "plan_meal":
        return plan_meal(ctx, config, payload)
    return {"done": f"No hay ninguna herramienta {tool} en el plugin de Tandoor."}


def refused_by_gate(ctx, tool, payload):
    """Lo que dijo el permiso de Tandoor para actuar: ``None`` si se puede, o la respuesta."""
    if ctx.gate(CLASS).verdict == "allow":
        return None
    what = {
        "create_recipe": "crear recetas en Tandoor",
        "update_recipe": "actualizar recetas en Tandoor",
        "set_recipe_image": "poner fotos a recetas en Tandoor",
        "plan_meal": "poner comidas en el menú de Tandoor",
    }.get(tool, "escribir en Tandoor")
    return {
        "done": f"No he tocado Tandoor: el plugin no tiene permiso para {what}. "
        "El dueño puede dárselo en Ajustes, en el plugin.",
        "done_work": False,
    }


def status(ctx, config):
    code, answer = send(config, "GET", "/api/recipe/?page_size=1")
    if code >= 400:
        raise TandoorProblem(failure(code, answer))
    if not isinstance(answer, (list, dict)):
        raise TandoorProblem(NOT_TANDOOR)
    total = count_of(answer)
    names = [str(t.get("name")) for t in meal_types(ctx, config) if t.get("name")]
    said = f"Tandoor responde en {config['base_url']}"
    if total is not None:
        said += f", con {total} recetas"
    if names:
        said += "; tipos de comida: " + ", ".join(names)
    return {"done": said + ".", "recipes": total, "meal_types": names}


def find_recipes(config, payload):
    query = " ".join(str(payload.get("query") or "").split())
    limit = payload.get("limit")
    limit = limit if isinstance(limit, int) and 1 <= limit <= 50 else 10
    found = search(config, query, limit)
    recipes = [
        {"id": r.get("id"), "name": str(r.get("name") or ""), "servings": r.get("servings")}
        for r in found
        if isinstance(r.get("id"), int)
    ]
    if not recipes:
        if query:
            return {"done": f"Tandoor no tiene recetas que coincidan con «{query}».", "recipes": []}
        return {"done": "Tandoor no tiene recetas todavía.", "recipes": []}
    names = ", ".join(r["name"] for r in recipes)
    if query:
        said = f"{len(recipes)} recetas de Tandoor con «{query}»: {names}."
        return {"done": said, "recipes": recipes}
    return {"done": f"Recetas de Tandoor: {names}.", "recipes": recipes}


def week_plan(ctx, config, payload):
    start = parse_day(payload.get("from")) or today(ctx)
    days = payload.get("days")
    days = days if isinstance(days, int) and 1 <= days <= 14 else 7
    end = start + timedelta(days=days - 1)
    entries = fetch_plan(ctx, config, start, end)
    grouped = group(entries, start, days)
    total = sum(len(d["meals"]) for d in grouped)
    if not total:
        return {
            "done": f"Tandoor no tiene nada planificado del {span(start, end)}.",
            "days": grouped,
        }
    return {
        "done": f"{total} comidas planificadas en Tandoor del {span(start, end)}.",
        "days": grouped,
    }


def create_recipe(ctx, config, payload):
    name = " ".join(str(payload.get("name") or "").split())
    if not name:
        return {"done": "No he creado nada: falta el nombre de la receta.", "created": False}
    note_id = payload.get("note_id") if isinstance(payload.get("note_id"), str) else None
    if note_id:
        earlier = linked_recipe(ctx, note_id)
        if earlier:
            return {
                "done": f"Esa nota ya tiene su receta en Tandoor: «{earlier.get('name')}».",
                "created": False,
                "recipe_id": earlier.get("recipe_id"),
            }
    body = {"name": name, "description": str(payload.get("description") or "").strip()}
    servings = payload.get("servings")
    if isinstance(servings, int) and servings > 0:
        body["servings"] = servings
    steps = [str(s).strip() for s in (payload.get("steps") or []) if str(s).strip()]
    ingredients = [str(i).strip() for i in (payload.get("ingredients") or []) if str(i).strip()]
    body["steps"] = recipe_steps(steps, ingredients)
    source_url = str(payload.get("source_url") or "").strip()
    if source_url:
        body["source_url"] = source_url
    code, answer = send(config, "POST", "/api/recipe/", body)
    if code >= 400:
        raise TandoorProblem(failure(code, answer))
    recipe_id = answer.get("id") if isinstance(answer, dict) else None
    if not isinstance(recipe_id, int):
        raise TandoorProblem("Tandoor no dijo el número de la receta que dice haber creado.")
    if note_id and PLAIN_ID.fullmatch(note_id):
        remember_recipe(ctx, note_id, recipe_id, name)
    said = f"Receta «{name}» creada en Tandoor"
    kept = read_back(config, recipe_id)
    if kept is None:
        return {"done": said + ".", "created": True, "recipe_id": recipe_id}
    got_steps, got_ingredients = kept
    said += f" con {got_steps} pasos y {got_ingredients} ingredientes"
    missed = []
    if steps and got_steps < len(steps):
        missed.append(f"{len(steps)} pasos")
    if ingredients and got_ingredients < len(ingredients):
        missed.append(f"{len(ingredients)} ingredientes")
    if missed:
        said += f"; no guardó todo lo escrito ({', '.join(missed)})"
    return {"done": said + ".", "created": True, "recipe_id": recipe_id}


def recipe_steps(steps, ingredients):
    """Pasos de Tandoor con sus ingredientes anidados (los ingredientes van en el primer paso).
    Cada paso lleva ``ingredients``, aunque sea vacío: Tandoor lo exige."""
    rows = [
        {"instruction": step, "order": index, "ingredients": []} for index, step in enumerate(steps)
    ]
    if ingredients:
        ingredient_rows = [
            {
                "amount": 0,
                "note": line,
                "original_text": line,
                "food": None,
                "unit": None,
                "order": index,
            }
            for index, line in enumerate(ingredients)
        ]
        if rows:
            rows[0]["ingredients"] = ingredient_rows
        else:
            rows = [{"instruction": "", "order": 0, "ingredients": ingredient_rows}]
    return rows


def update_recipe(ctx, config, payload):
    recipe_id = payload.get("recipe_id")
    if not isinstance(recipe_id, int) or recipe_id < 1:
        return {
            "done": "No he actualizado nada: falta el número de la receta en Tandoor.",
            "updated": False,
        }
    body = {}
    name = " ".join(str(payload.get("name") or "").split())
    if name:
        body["name"] = name
    if "description" in payload:
        body["description"] = str(payload.get("description") or "").strip()
    servings = payload.get("servings")
    if isinstance(servings, int) and servings > 0:
        body["servings"] = servings
    steps = [str(s).strip() for s in (payload.get("steps") or []) if str(s).strip()]
    ingredients = [str(i).strip() for i in (payload.get("ingredients") or []) if str(i).strip()]
    if steps or ingredients:
        steps, ingredients = with_the_rest(config, recipe_id, steps, ingredients)
        body["steps"] = recipe_steps(steps, ingredients)
    if not body:
        return {
            "done": "No he actualizado nada: no indicaste campos que cambiar.",
            "updated": False,
        }
    code, answer = send(config, "PATCH", f"/api/recipe/{recipe_id}/", body)
    if code >= 400:
        raise TandoorProblem(failure(code, answer))
    said = "Receta actualizada en Tandoor"
    kept = read_back(config, recipe_id)
    if kept is None:
        return {"done": said + ".", "updated": True, "recipe_id": recipe_id}
    got_steps, got_ingredients = kept
    said += f" con {got_steps} pasos y {got_ingredients} ingredientes"
    missed = []
    if steps and got_steps < len(steps):
        missed.append(f"{len(steps)} pasos")
    if ingredients and got_ingredients < len(ingredients):
        missed.append(f"{len(ingredients)} ingredientes")
    if missed:
        said += f"; no guardó todo lo escrito ({', '.join(missed)})"
    return {"done": said + ".", "updated": True, "recipe_id": recipe_id}


def with_the_rest(config, recipe_id, steps, ingredients):
    """Los pasos y los ingredientes que mandar cuando solo cambia una de las dos cosas: Tandoor
    guarda los ingredientes dentro de los pasos, así que mandar solo una borraría la otra."""
    if steps and ingredients:
        return steps, ingredients
    code, recipe = send(config, "GET", f"/api/recipe/{recipe_id}/")
    if code >= 400:
        raise TandoorProblem(failure(code, recipe))
    if not isinstance(recipe, dict):
        raise TandoorProblem(NOT_TANDOOR)
    now = [s for s in (recipe.get("steps") or []) if isinstance(s, dict)]
    if not steps:
        steps = [str(s.get("instruction") or "").strip() for s in now]
    if not ingredients:
        ingredients = [
            ingredient_text(i)
            for s in now
            for i in (s.get("ingredients") or [])
            if isinstance(i, dict)
        ]
    return [s for s in steps if s], [i for i in ingredients if i]


def ingredient_text(row):
    """Un ingrediente de Tandoor en una línea: su texto original, o cantidad, unidad, alimento y
    nota."""
    said = " ".join(str(row.get("original_text") or "").split())
    if said:
        return said
    amount = row.get("amount")
    parts = []
    if isinstance(amount, (int, float)) and amount and not row.get("no_amount"):
        parts.append(f"{amount:g}")
    for key in ("unit", "food"):
        named = row.get(key)
        if isinstance(named, dict) and named.get("name"):
            parts.append(str(named["name"]))
    if row.get("note"):
        parts.append(str(row["note"]))
    return " ".join(" ".join(parts).split())


def kind_of(content):
    """El tipo de imagen que son los bytes por cómo empiezan, o ``None``."""
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def what_it_is(content):
    """Qué es lo que no es una imagen que Tandoor guarda, en palabras."""
    if content[4:8] == b"ftyp":
        brand = content[8:12]
        if brand in (b"avif", b"avis"):
            return "una imagen AVIF"
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
            return "una imagen HEIC (la de las fotos del iPhone)"
    if content.lstrip()[:1] == b"<":
        return "una página web, no una imagen"
    return "un archivo que no es una imagen JPEG, PNG, WebP o GIF"


def jpeg_segments(content):
    """(inicio, marcador, fin) de cada segmento de cabecera de un JPEG, hasta el de la imagen."""
    at = 2
    while at + 4 <= len(content) and content[at] == 0xFF:
        marker = content[at + 1]
        if marker == 0xFF:  # relleno
            at += 1
            continue
        end = at + 2 + int.from_bytes(content[at + 2 : at + 4], "big")
        yield at, marker, end
        if marker == 0xDA:  # empieza la imagen: no hay más cabeceras
            return
        at = end


def without_mpf(content):
    """El JPEG sin su segmento MPF (APP2), el que añaden los iPhone y muchos móviles para una
    segunda imagen: Pillow lo lee entonces como MPO, que Tandoor no guarda; sin él es un JPEG."""
    for start, marker, end in jpeg_segments(content):
        if marker == 0xE2 and content[start + 4 : start + 8] == b"MPF\x00":
            return content[:start] + content[end:]
    return content


def dimensions(content, kind):
    """(ancho, alto) leídos de la cabecera de la imagen, o ``None`` si no se encuentran."""
    if kind == "image/png" and len(content) >= 24:
        return int.from_bytes(content[16:20], "big"), int.from_bytes(content[20:24], "big")
    if kind == "image/gif" and len(content) >= 10:
        return int.from_bytes(content[6:8], "little"), int.from_bytes(content[8:10], "little")
    if kind == "image/webp" and len(content) >= 30:
        chunk = content[12:16]
        if chunk == b"VP8X":
            return (
                int.from_bytes(content[24:27], "little") + 1,
                int.from_bytes(content[27:30], "little") + 1,
            )
        if chunk == b"VP8L":
            bits = int.from_bytes(content[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8 ":
            return (
                int.from_bytes(content[26:28], "little") & 0x3FFF,
                int.from_bytes(content[28:30], "little") & 0x3FFF,
            )
    if kind == "image/jpeg":
        for start, marker, _end in jpeg_segments(content):
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return (
                    int.from_bytes(content[start + 7 : start + 9], "big"),
                    int.from_bytes(content[start + 5 : start + 7], "big"),
                )
    return None


def for_tandoor(content):
    """(bytes, tipo) tal como Tandoor los guarda, o (None, por qué no) en palabras del dueño."""
    kind = kind_of(content)
    if kind is None:
        return None, f"es {what_it_is(content)}; Tandoor solo guarda fotos JPEG, PNG, WebP o GIF"
    if kind == "image/jpeg":
        content = without_mpf(content)
    size = dimensions(content, kind)
    if size and size[0] * size[1] > MAX_PIXELS:
        width, height = size
        return None, (
            f"mide {width}×{height} ({width * height / 1e6:.0f} megapíxeles) y Tandoor no guarda "
            "fotos de más de 15; mándala más pequeña"
        )
    return content, kind


def set_recipe_image(ctx, config, payload):
    recipe_id = payload.get("recipe_id")
    if not isinstance(recipe_id, int) or recipe_id < 1:
        return {
            "done": "No he puesto la foto: falta el número de la receta en Tandoor.",
            "image_set": False,
        }
    attachment_id = payload.get("attachment_id")
    image_base64 = payload.get("image_base64")
    if isinstance(image_base64, str) and image_base64.strip():
        raw = image_base64.strip()
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        try:
            content = base64.b64decode(raw, validate=True)
        except Exception:
            return {
                "done": "No he puesto la foto: la imagen no es base64 válido.",
                "image_set": False,
            }
    elif isinstance(attachment_id, str) and attachment_id.strip():
        try:
            content, _declared = ctx.read_attachment(attachment_id.strip())
        except LookupError:
            return {
                "done": "No he puesto la foto: ese adjunto ya no está en la nota.",
                "image_set": False,
            }
        except ValueError as error:
            return {"done": f"No he puesto la foto: {error}.", "image_set": False}
    else:
        return {"done": "No he puesto la foto: falta el adjunto o la imagen.", "image_set": False}
    if not content:
        return {"done": "No he puesto la foto: el adjunto está vacío.", "image_set": False}
    content, mime = for_tandoor(bytes(content))
    if content is None:
        return {"done": f"No he puesto la foto: {mime}.", "image_set": False}
    ext = IMAGE_TYPES[mime]
    boundary = "----GlueOS" + secrets.token_hex(12)
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="photo.{ext}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode()
    body = head + bytes(content) + f"\r\n--{boundary}--\r\n".encode("ascii")
    code, answer = send_bytes(
        config,
        "PUT",
        f"/api/recipe/{recipe_id}/image/",
        body,
        f"multipart/form-data; boundary={boundary}",
    )
    if code == 400 and UNSUPPORTED in str(answer):
        raise TandoorProblem(
            "Tandoor no aceptó la imagen: solo guarda fotos JPEG, PNG, WebP o GIF de hasta 15 "
            "megapíxeles."
        )
    if code >= 400:
        raise TandoorProblem(failure(code, answer))
    check_code, recipe = send(config, "GET", f"/api/recipe/{recipe_id}/")
    if check_code < 400 and isinstance(recipe, dict) and not recipe.get("image"):
        raise TandoorProblem("Tandoor respondió pero no guardó la foto de la receta.")
    return {"done": "Foto puesta a la receta en Tandoor.", "image_set": True}


def plan_meal(ctx, config, payload):
    day = parse_day(payload.get("date"))
    if day is None:
        return {"done": "No he planificado nada: falta el día (AAAA-MM-DD).", "planned": False}
    wanted = " ".join(str(payload.get("meal") or "").split())
    if not wanted:
        return {"done": "No he planificado nada: falta el tipo de comida.", "planned": False}
    types = meal_types(ctx, config)
    chosen = pick_meal_type(types, wanted)
    if chosen is None:
        names = ", ".join(str(t.get("name")) for t in types if t.get("name"))
        return {
            "done": f"No he planificado nada: Tandoor no tiene un tipo de comida «{wanted}»"
            + (f"; tiene: {names}." if names else "."),
            "planned": False,
            "meal_types": names,
        }
    recipe, problem = pick_recipe(config, payload)
    if problem is not None:
        return problem
    answer = post_plan(ctx, config, plan_bodies(day, chosen, recipe, payload))
    entry_id = answer.get("id") if isinstance(answer, dict) else None
    with contextlib.suppress(TandoorProblem):  # el bloque de inicio cuenta el cambio en seguida
        publish_week(ctx, config)
    meal_name = str(chosen.get("name") or wanted)
    return {
        "done": f"«{recipe['name']}» está en el menú del {span(day, day)} ({meal_name}).",
        "planned": True,
        "id": entry_id,
    }


def pick_meal_type(types, wanted):
    """El tipo de comida de Tandoor que nombra el asistente, o ``None`` si no hay uno claro."""
    if not types:
        return {"name": wanted}
    folded = fold(wanted)
    exact = [t for t in types if fold(str(t.get("name") or "")) == folded]
    if exact:
        return exact[0]
    part = [
        t
        for t in types
        if folded in fold(str(t.get("name") or "")) or fold(str(t.get("name") or "")) in folded
    ]
    if len(part) == 1:
        return part[0]
    return None


def pick_recipe(config, payload):
    """(receta, None) o (None, respuesta): una sola receta, nunca adivinada."""
    recipe_id = payload.get("recipe_id")
    if isinstance(recipe_id, int):
        code, answer = send(config, "GET", f"/api/recipe/{recipe_id}/")
        if code >= 400:
            raise TandoorProblem(failure(code, answer))
        if not isinstance(answer, dict) or not isinstance(answer.get("id"), int):
            raise TandoorProblem("Tandoor no devolvió esa receta.")
        return {"id": answer["id"], "name": str(answer.get("name") or "")}, None
    wanted = " ".join(str(payload.get("recipe_name") or "").split())
    if not wanted:
        return None, {
            "done": "No he planificado nada: falta la receta (su número o su nombre).",
            "planned": False,
        }
    found = [r for r in search(config, wanted, 10) if isinstance(r.get("id"), int)]
    exact = [r for r in found if fold(str(r.get("name") or "")) == fold(wanted)]
    matches = exact or found
    if not matches:
        return None, {
            "done": f"No he planificado nada: Tandoor no tiene ninguna receta que coincida con "
            f"«{wanted}».",
            "planned": False,
            "candidates": [],
        }
    if len(matches) > 1:
        names = "; ".join(str(r.get("name")) for r in matches[:5])
        return None, {
            "done": f"No he planificado nada: hay varias recetas con «{wanted}» ({names}). "
            "Pide una por su nombre exacto o su número.",
            "planned": False,
            "candidates": [
                {"id": r.get("id"), "name": str(r.get("name") or "")} for r in matches[:5]
            ],
        }
    return {"id": matches[0]["id"], "name": str(matches[0].get("name") or wanted)}, None


def plan_bodies(day, meal_type, recipe, payload):
    """Las formas de cuerpo que Tandoor puede aceptar para una comida del menú, en orden."""
    base = {"date": day.isoformat()}
    servings = payload.get("servings")
    if isinstance(servings, int) and servings > 0:
        base["servings"] = servings
    note = str(payload.get("note") or "").strip()
    if note:
        base["note"] = note
    meal_name = str(meal_type.get("name") or "")
    meal_id = meal_type.get("id")
    recipe_id, recipe_name = recipe["id"], recipe["name"]
    bodies = []
    if isinstance(meal_id, int):
        bodies.append(
            (
                "objects",
                {
                    **base,
                    "meal_type": {"id": meal_id, "name": meal_name},
                    "recipe": {"id": recipe_id, "name": recipe_name},
                },
            )
        )
        bodies.append(("ids", {**base, "meal_type": meal_id, "recipe": recipe_id}))
    if meal_name:
        bodies.append(
            (
                "name-objects",
                {
                    **base,
                    "meal_type": {"name": meal_name},
                    "recipe": {"id": recipe_id, "name": recipe_name},
                },
            )
        )
        bodies.append(("name-ids", {**base, "meal_type": meal_name, "recipe": recipe_id}))
    return bodies


def post_plan(ctx, config, bodies):
    """Pone la comida probando la forma y el camino que Tandoor aceptó la última vez primero."""
    api = load_api(ctx)
    order = list(bodies)
    if api.get("mealplan_shape"):
        order.sort(key=lambda pair: 0 if pair[0] == api["mealplan_shape"] else 1)
    last = (500, "")
    for path in candidate_paths(api.get("mealplan_path"), MEALPLAN_PATHS):
        for shape, body in order:
            code, answer = send(config, "POST", f"{path}/", body)
            if code < 400 and (answer is None or isinstance(answer, (list, dict))):
                save_api(ctx, {"mealplan_path": path, "mealplan_shape": shape})
                return answer if isinstance(answer, dict) else {}
            last = (code, answer)
            if code not in (400, 404, 405):
                raise TandoorProblem(failure(code, answer))
    raise TandoorProblem(failure(*last))


# --- Tandoor ---


def read_config(config):
    """``{"base_url", "token"}``, o un problema en palabras del dueño."""
    base_url, token = config.get("base_url"), config.get("api_token")
    if not isinstance(base_url, str) or not isinstance(token, str):
        raise TandoorProblem(MISSING)
    base_url, token = base_url.strip(), token.strip()
    if not base_url or not token:
        raise TandoorProblem(MISSING)
    if not re.match(r"https?://[^/\s]+", base_url):
        raise TandoorProblem("La dirección de Tandoor debe empezar por http:// o https://.")
    if "\n" in token or "\r" in token:
        raise TandoorProblem("El token de Tandoor debe ser una sola línea de texto.")
    # pegar la cabecera entera («Token abc», «Bearer abc») vale igual que pegar solo «abc»
    token = re.sub(r"^(token|bearer)\s+", "", token, flags=re.IGNORECASE).strip()
    if not token:
        raise TandoorProblem(MISSING)
    return {"base_url": base_url.rstrip("/"), "token": token}


SCHEMES = ("token", "bearer", "session")  # las cabeceras que Tandoor acepta, en orden
# Cloudflare (Error 1010) bloquea por la firma del navegador: sin un User-Agent de navegador la
# petición no llega a Tandoor y su 403 parece un token rechazado.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)


def auth_headers(scheme, token):
    """La cabecera con la que Tandoor acepta el token: sesión (allauth), OAuth2 o su token de
    API."""
    if scheme == "session":
        return {"X-Session-Token": token}
    if scheme == "bearer":
        return {"Authorization": f"Bearer {token}"}
    return {"Authorization": f"Token {token}"}


def send(config, method, path, body=None, timeout=TIMEOUT_SECONDS):
    """(código, respuesta) de una petición JSON a Tandoor."""
    if body is None:
        return send_bytes(config, method, path, None, None, timeout)
    data = json.dumps(body).encode("utf-8")
    return send_bytes(config, method, path, data, "application/json", timeout)


def send_bytes(config, method, path, data, content_type, timeout=TIMEOUT_SECONDS):
    """(código, respuesta) probando las cabeceras que Tandoor acepta; usa la que vale."""
    tried = [config["scheme"]] if config.get("scheme") else []
    tried += [scheme for scheme in SCHEMES if scheme not in tried]
    code, answer = 500, ""
    for scheme in tried:
        code, answer = send_as(config, scheme, method, path, data, content_type, timeout)
        if code not in (401, 403):
            config["scheme"] = scheme
            return code, answer
    return code, answer


def send_as(config, scheme, method, path, data, content_type, timeout=TIMEOUT_SECONDS):
    """(código, respuesta): el JSON ya leído, o el texto de lo que dijo Tandoor."""
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        **auth_headers(scheme, config["token"]),
    }
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(
        config["base_url"] + path, data=data, method=method, headers=headers
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            request, timeout=timeout
        ) as response:
            code, raw = response.status, response.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as error:
        code = error.code
        if code == 403 and error.headers and error.headers.get("X-Gluos-Refused"):
            error.close()
            raise Fenced(FENCED) from None
        try:
            raw = error.read(MAX_SAID * 8)
        except Exception:
            raw = b""
        error.close()
        return code, raw.decode("utf-8", "replace")
    except TimeoutError:
        raise TandoorProblem(LATE) from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise TandoorProblem(LATE) from None
        raise TandoorProblem(UNREACHABLE) from None
    except OSError:
        raise TandoorProblem(UNREACHABLE) from None
    if len(raw) > MAX_ANSWER:
        raise TandoorProblem("Tandoor devolvió una respuesta demasiado grande para leerla.")
    text = raw.decode("utf-8", "replace")
    if code >= 300:
        return code, text
    if not text.strip():
        return code, None
    try:
        return code, json.loads(text)
    except ValueError:
        return code, text


def from_tandoor(detail):
    """True si el cuerpo del error lo escribió Tandoor (JSON con «detail»), no un proxy por
    delante."""
    try:
        body = json.loads(detail)
    except (TypeError, ValueError):
        return False
    return isinstance(body, dict) and isinstance(body.get("detail"), str)


def failure(code, detail):
    if code in (401, 403):
        said = " ".join(str(detail or "").split())[:MAX_SAID]
        if said and not from_tandoor(detail):
            return (
                "La petición no llegó a Tandoor: algo por delante de él la bloqueó (403). "
                f"Lo que respondió: {said}"
            )
        return (
            "Tandoor no aceptó el token. Revisa el token de API en los ajustes del plugin "
            "(el de «Restablecer token de API» de tu perfil; también vale el token de "
            "sesión de la web o uno OAuth2)."
        )

    if 300 <= code < 400:
        return "Tandoor mandó esa petición a otra dirección. Revisa su dirección en los ajustes."
    if code == 404:
        return "Tandoor no tiene esa dirección. Revisa su dirección en los ajustes del plugin."
    if code == 400:
        said = " ".join(str(detail or "").split())[:MAX_SAID]
        return f"Tandoor rechazó los datos: {said}" if said else "Tandoor rechazó los datos."
    return f"Tandoor respondió con un error ({code})."


def search(config, query, limit):
    """Recetas de Tandoor tal como llegan: una lista de diccionarios."""
    path = f"/api/recipe/?page_size={limit}"
    if query:
        path += "&query=" + urllib.parse.quote(query)
    code, answer = send(config, "GET", path)
    if code >= 400:
        raise TandoorProblem(failure(code, answer))
    if not isinstance(answer, (list, dict)):
        raise TandoorProblem(NOT_TANDOOR)
    return items_of(answer)[:limit]


def read_back(config, recipe_id):
    """(pasos, ingredientes) que Tandoor guardó de esa receta, o ``None`` si no se pudo leer."""
    code, answer = send(config, "GET", f"/api/recipe/{recipe_id}/")
    if code >= 400 or not isinstance(answer, dict):
        return None
    steps, ingredients = answer.get("steps"), answer.get("ingredients")
    got_steps = len(steps) if isinstance(steps, list) else 0
    nested = sum(
        len(step.get("ingredients"))
        for step in (steps or [])
        if isinstance(step, dict) and isinstance(step.get("ingredients"), list)
    )
    top = len(ingredients) if isinstance(ingredients, list) else 0
    return got_steps, (nested if nested else top)


def meal_types(ctx, config):
    """Los tipos de comida de Tandoor (``[{id, name}]``), o ``[]`` si no los da."""
    api = load_api(ctx)
    for path in candidate_paths(api.get("mealtype_path"), MEALTYPE_PATHS):
        code, answer = send(config, "GET", f"{path}/?page_size=50")
        if code < 400 and isinstance(answer, (list, dict)):
            save_api(ctx, {"mealtype_path": path})
            return items_of(answer)
    return []


def fetch_plan(ctx, config, start, end):
    """Las comidas del menú entre dos días, cada una con su día."""
    api = load_api(ctx)
    last = (500, "")
    for path in candidate_paths(api.get("mealplan_path"), MEALPLAN_PATHS):
        for wanted in (
            f"{path}/date/{start.isoformat()}/{end.isoformat()}/",
            f"{path}/?from_date={start.isoformat()}&to_date={end.isoformat()}&page_size=200",
        ):
            code, answer = send(config, "GET", wanted)
            if code < 400 and isinstance(answer, (list, dict)):
                save_api(ctx, {"mealplan_path": path})
                return [entry_of(raw) for raw in flatten_plan(answer)]
            last = (code, answer)
    raise TandoorProblem(failure(*last))


def candidate_paths(remembered, defaults):
    paths, seen = [], set()
    for path in ([remembered] if remembered else []) + list(defaults):
        if path and path not in seen:
            seen.add(path)
            paths.append(path)
    return paths


def flatten_plan(answer):
    """Las comidas de la respuesta, sea una lista, ``{results}`` o ``{día: [comidas]}``."""
    if isinstance(answer, list):
        return [raw for raw in answer if isinstance(raw, dict)]
    if not isinstance(answer, dict):
        return []
    if isinstance(answer.get("results"), list):
        return [raw for raw in answer["results"] if isinstance(raw, dict)]
    found = []
    for key, value in answer.items():
        if not DAY_RE.match(str(key)):
            continue
        if isinstance(value, list):
            for raw in value:
                if isinstance(raw, dict):
                    found.append(raw if raw.get("date") else {**raw, "date": key})
        elif isinstance(value, dict):
            found.append(value if value.get("date") else {**value, "date": key})
    return found


def entry_of(raw):
    """Una comida del menú en lo que este plugin cuenta de ella."""
    meal = raw.get("meal_type")
    if isinstance(meal, dict):
        meal_name = str(meal.get("name") or "")
    elif isinstance(meal, str):
        meal_name = meal
    else:
        meal_name = str(raw.get("meal_type_name") or "")
    recipe = raw.get("recipe")
    if isinstance(recipe, dict):
        recipe_name, recipe_id = str(recipe.get("name") or raw.get("title") or ""), recipe.get("id")
    elif isinstance(recipe, int):
        recipe_name, recipe_id = str(raw.get("recipe_name") or raw.get("title") or ""), recipe
    else:
        recipe_name, recipe_id = str(raw.get("recipe_name") or raw.get("title") or ""), None
    return {
        "id": raw.get("id"),
        "date": str(raw.get("date") or "")[:10],
        "meal": meal_name,
        "recipe": recipe_name,
        "recipe_id": recipe_id,
        "note": str(raw.get("note") or ""),
        "servings": raw.get("servings"),
    }


def group(entries, start, days):
    grouped = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        key = day.isoformat()
        grouped.append(
            {
                "date": key,
                "weekday": WEEKDAYS[day.weekday()],
                "meals": [e for e in entries if e["date"] == key],
            }
        )
    return grouped


# --- registros ---


def load_api(ctx):
    for row in records_of(ctx, "api"):
        if getattr(row, "id", None) == API_RECORD:
            return dict(row.data)
    return {}


def save_api(ctx, updates):
    data = load_api(ctx)
    data.update({key: value for key, value in updates.items() if value is not None})
    ctx.put_record("api", data, record_id=API_RECORD)


def linked_recipe(ctx, note_id):
    for row in ctx.query_page("recipes", target_object_id=note_id)["records"]:
        if row.data.get("object_id") == note_id:
            return row.data
    return None


def remember_recipe(ctx, note_id, recipe_id, name):
    # la receta ya está en Tandoor; el enlace con la nota es solo una nota mía
    with contextlib.suppress(Exception):
        ctx.put_record(
            "recipes",
            {"object_id": note_id, "recipe_id": recipe_id, "name": name},
            target_object_id=note_id,
            record_id=f"{PLUGIN}:{note_id}",
        )


def records_of(ctx, collection):
    return list(ctx.query_page(collection)["records"])


# --- el bloque de inicio ---


def keep_week(ctx):
    """La tarea de cada mañana: el menú de la semana en Home, si hay con qué."""
    if not ctx.config.get("base_url") or not ctx.config.get("api_token"):
        return None
    config = read_config(ctx.config)
    return publish_week(ctx, config)


def publish_week(ctx, config):
    day = today(ctx)
    start = day - timedelta(days=day.weekday())
    end = start + timedelta(days=6)
    grouped = group(fetch_plan(ctx, config, start, end), start, 7)
    rows = []
    for day in grouped:
        if not day["meals"]:
            continue
        said = " · ".join(
            f"{m['meal']}: {m['recipe'] or m['note'] or 'sin receta'}".strip() for m in day["meals"]
        )
        rows.append({"title": f"{day['weekday']} {int(day['date'][8:10])}", "caption": said})
    surface_id = f"plugin:{PLUGIN}:week"
    if not rows:
        ctx.remove_surface(surface_id)
        return {"days": 0}
    components = [
        {"id": "root", "component": "Column", "children": ["head", "days"], "gap": "small"},
        {"id": "head", "component": "Text", "variant": "title", "text": "Menú de la semana"},
        {"id": "days", "component": "List", "items": rows[:8]},
    ]
    ends = datetime.combine(start + timedelta(days=7), time(), ctx.policy.timezone)
    expires_at = ends.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    ctx.publish_surface("glance", components, surface_id=surface_id, expires_at=expires_at)
    return {"days": len(rows)}


# --- palabras ---


def items_of(answer):
    if isinstance(answer, list):
        return [item for item in answer if isinstance(item, dict)]
    if isinstance(answer, dict):
        for key in ("results", "items"):
            if isinstance(answer.get(key), list):
                return [item for item in answer[key] if isinstance(item, dict)]
    return []


def count_of(answer):
    if isinstance(answer, dict) and isinstance(answer.get("count"), int):
        return answer["count"]
    if isinstance(answer, list) or (isinstance(answer, dict) and "results" in answer):
        return len(items_of(answer))
    return None


def today(ctx):
    """El día del dueño, en su zona, no en la del servidor."""
    return ctx.at.astimezone(ctx.policy.timezone).date()


def parse_day(value):
    if not isinstance(value, str) or not DAY_RE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def fold(text):
    plain = unicodedata.normalize("NFKD", str(text))
    return "".join(ch for ch in plain if not unicodedata.combining(ch)).casefold().strip()


def span(start, end):
    """Un día o un trecho, en palabras: «jueves 24 de diciembre»."""
    first = f"{WEEKDAYS[start.weekday()].lower()} {start.day} de {MONTHS[start.month - 1]}"
    if start == end:
        return first
    last = f"{WEEKDAYS[end.weekday()].lower()} {end.day} de {MONTHS[end.month - 1]}"
    return f"{first} al {last}"


# --- la comprobación de la página de ajustes ---

NO_ADDRESS = "Escribe la dirección donde abres Tandoor, por ejemplo http://192.168.1.20:8080."
NO_TOKEN = (
    "Escribe el token de API de Tandoor. Está en tu perfil de Tandoor, en «Restablecer token"
    " de API»."
)
ONE_LINE = "El token de Tandoor es una sola línea: cópialo otra vez, sin saltos."
TOKEN_REFUSED = (
    "Tandoor no acepta este token. Crea otro en tu perfil de Tandoor con «Restablecer token de"
    " API» y pégalo entero."
)
NOTHING = (
    "En esta dirección no responde nada, o no es Tandoor. Revisa la dirección donde lo abres y que"
    " esté en marcha. Si Gluos va en Docker, «localhost» no es tu ordenador."
)
ELSEWHERE = (
    "Esta dirección manda a otra. Escribe la que ves en el navegador al abrir Tandoor, con"
    " https:// si la usa."
)


def check(ctx):
    """La comprobación de la página de ajustes (PST.13): una parte, la del grupo ``tandoor``,
    con una llamada barata (una receta de ``/api/recipe/``, para contarlas, con cada cabecera que
    Tandoor acepta) y poco tiempo de espera, y un problema bajo el ajuste que falla. Tandoor no
    dice a quién pertenece un token en esa llamada, así que dice cuántas recetas hay. Solo lee, y
    sus palabras nunca llevan el token ni la dirección."""
    part = {"id": "tandoor", "title": "Tandoor", "ok": False}

    def wrong(says, key, message):
        return {"parts": [{**part, "says": says}], "problems": [{"key": key, "message": message}]}

    base_url, token = ctx.config.get("base_url"), ctx.config.get("api_token")
    if not isinstance(base_url, str) or not re.match(r"https?://[^/\s]+", base_url.strip()):
        return wrong("Sin dirección", "base_url", NO_ADDRESS)
    token = token.strip() if isinstance(token, str) else ""
    if "\n" in token or "\r" in token:
        return wrong("El token no vale", "api_token", ONE_LINE)
    try:
        config = read_config(ctx.config)  # la dirección vale: solo puede fallar el token
    except TandoorProblem:
        return wrong("Sin token", "api_token", NO_TOKEN)
    nothing = wrong("No responde", "base_url", NOTHING)
    try:
        code, answer = send(config, "GET", "/api/recipe/?page_size=1", timeout=CHECK_TIMEOUT)
    except Fenced:
        return {"parts": [{**part, "says": "Gluos no le deja llegar a tu red: permítela aquí"}]}
    except TandoorProblem:  # nada responde, o no a tiempo
        return nothing
    if code in (401, 403):
        if str(answer or "").strip() and not from_tandoor(answer):  # un proxy, no Tandoor
            return {"parts": [{**part, "says": "Algo por delante de Tandoor bloquea la petición"}]}
        return wrong("No acepta el token", "api_token", TOKEN_REFUSED)
    if 300 <= code < 400:
        return wrong("Manda a otra dirección", "base_url", ELSEWHERE)
    if code == 404 or (code < 300 and not isinstance(answer, (list, dict))):
        return nothing  # no hay esa ruta, o responde algo que no es JSON: no es Tandoor
    if code >= 300:  # ocupado o fallando: no es culpa de ningún ajuste
        return {"parts": [{**part, "says": "Responde con un error: prueba en un rato"}]}
    total = count_of(answer)
    if total is None:  # JSON, pero no una página de recetas: no es Tandoor
        return nothing
    said = f"Conectado · {total} receta{'' if total == 1 else 's'}"
    return {"parts": [{**part, "ok": True, "says": said}]}
