"""Donetick en GlueOS: tareas de hoy y vencidas en Home, y herramientas para el asistente.

Conecta con la instancia de Donetick del dueño (su aplicación de tareas del hogar):

- ``GET /api/v1/chores/`` -> ``{"res": [...]}``: las tareas, con ``id``, ``name``,
  ``nextDueDate`` (UTC, ``null`` en las ``once`` sin fecha), ``frequencyType``, ``isActive``...
- ``POST /api/v1/chores/{id}/do`` con ``{"completedTime", "notes"}``: marca una tarea hecha.
- ``POST /api/v1/chores/`` con ``nextDueDate``, ``frequencyType``, ``frequencyMetadata.time``
  (hora local) e ``isRolling: true``: crea una tarea, de una vez o recurrente.
- ``GET /api/v1/chores/history?limit=1`` -> lo completado hoy sin una llamada por tarea.

La API usa la cabecera ``secretkey: <token>`` (no ``Authorization: Bearer``). Los ajustes son
``base_url``, ``api_token`` (secreto) y ``timezone`` (por defecto ``Europe/Madrid``). Las fechas
de Donetick vienen en UTC; se comparan siempre en la zona horaria del dueño.

El plugin se instala apagado: el dueño rellena la dirección y el token, y lo enciende. El cron
cada 30 minutos vuelve a dibujar la tarjeta de Home; el círculo de cada fila y la orden
«Nueva tarea» actúan al momento. Completar y crear cambian algo fuera de GlueOS y pasan por el
permiso ``donetick_chore`` (con aprobación si el dueño lo pidió así).
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PLUGIN = "donetick"
CLASS = "donetick_chore"
TIMEOUT_SECONDS = 15
CHECK_TIMEOUT = 6  # la comprobación de los ajustes: una llamada, lejos de los 15 s del servidor
MAX_ANSWER = 1_000_000
MAX_SAID = 300
SURFACE_ID = f"plugin:{PLUGIN}:today"
READS = ("list_chores",)
FREQUENCIES = ("once", "daily", "weekly", "monthly", "yearly")
MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
WEEKDAYS = {
    "lunes": 0, "martes": 1, "miercoles": 2, "miércoles": 2,
    "jueves": 3, "viernes": 4, "sabado": 5, "sábado": 5, "domingo": 6,
}  # fmt: skip
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)
UNREACHABLE = (
    "No se pudo llegar a Donetick. Comprueba su dirección en los ajustes del plugin "
    "y que esté en marcha."
)
MISSING = "Faltan la dirección o el token de Donetick en los ajustes del plugin."
BAD_URL = "La dirección de Donetick debe empezar por http:// o https://."
AUTH = "Donetick no acepta ese token. Revisa el token de API en los ajustes del plugin."
NOT_FOUND = "Donetick no encuentra esa tarea."
TIMEOUT = "Donetick no respondió a tiempo. Comprueba que está en marcha."
FENCED = (
    "Gluos no deja al plugin llegar a Donetick: permite tu red en la página del plugin."
)


class DonetickProblem(RuntimeError):
    """Algo que solo el dueño puede arreglar, o una respuesta que no se entiende."""

    for_owner = True


class Fenced(DonetickProblem):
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
        return refresh_home(ctx)
    if where == "action":
        if trigger.get("id") == "do":
            return action_do(ctx, payload or {})
        if trigger.get("id") == "new":
            return action_new(ctx, payload or {})
        return None
    if where == "on_approval_decided":
        return approval_decided(ctx, payload or {})
    if where == "tool":
        return called(ctx, trigger.get("name"), payload or {})
    return None


# --- herramientas del asistente ---


def called(ctx, tool, payload):
    if tool not in READS:
        refused = refused_by_gate(ctx, tool, payload)
        if refused is not None:
            return refused
    config = read_config(ctx.config)
    if tool == "list_chores":
        return list_chores(config)
    if tool == "complete_chore":
        return complete_chore(ctx, config, payload)
    if tool == "create_chore":
        return create_chore(ctx, config, payload)
    return {"done": f"No hay ninguna herramienta {tool} en el plugin de Donetick."}


def refused_by_gate(ctx, tool, payload):
    if ctx.gate(CLASS).verdict == "allow":
        return None
    if tool == "complete_chore":
        what = "marcar tareas como hechas en Donetick"
        return {
            "done": f"No he tocado Donetick: el plugin no tiene permiso para {what}. "
                    "El dueño puede dárselo en Ajustes, en el plugin.",
            "done_work": False,
        }
    what = "crear tareas en Donetick"
    return {
        "done": f"No he tocado Donetick: el plugin no tiene permiso para {what}. "
                "El dueño puede dárselo en Ajustes, en el plugin.",
        "done_work": False,
    }


def list_chores(config):
    items, now_local, tz = fetch_today(config)
    completed = completed_today(config, now_local, tz)
    pieces = []
    if items["today"]:
        pieces.append("Para hoy: " + ", ".join(c["name"] for c in items["today"][:12]))
    if items["overdue"]:
        pieces.append("Vencidas: " + ", ".join(c["name"] for c in items["overdue"][:12]))
    if not pieces:
        said = "Donetick no tiene tareas para hoy ni vencidas"
    else:
        said = "Tareas de Donetick · " + " · ".join(pieces)
    if completed:
        said += " · 1 hecha hoy" if completed == 1 else f" · {completed} hechas hoy"
    return {
        "done": said + ".",
        "today": items["today"],
        "overdue": items["overdue"],
        "completed_today": completed,
    }


def complete_chore(ctx, config, payload):
    chore_id = payload.get("id")
    if not isinstance(chore_id, int) or isinstance(chore_id, bool) or chore_id < 1:
        return {"done": "No he marcado nada: falta el id de la tarea de Donetick.", "done_work": False}
    notes = payload.get("notes") if isinstance(payload.get("notes"), str) else None
    perform_complete(config, chore_id, notes)
    refresh_quietly(ctx, config)
    return {"done": f"Tarea de Donetick {chore_id} marcada como hecha.", "chore_id": chore_id}


def create_chore(ctx, config, payload):
    name = " ".join(str(payload.get("name") or "").split())
    if not name:
        return {"done": "No he creado nada: falta el nombre de la tarea.", "created": False}
    result = perform_create(config, name, payload)
    refresh_quietly(ctx, config)
    return {
        "done": f"Tarea creada en Donetick: «{name}»" + due_suffix(result),
        "chore_id": result["id"],
    }


# --- acciones de la tarjeta y la barra de órdenes ---


def action_do(ctx, payload):
    chore_id = payload.get("id")
    if not isinstance(chore_id, int) or isinstance(chore_id, bool) or chore_id < 1:
        return {"done": "Esa tarea no es de Donetick.", "done_work": False}
    name = payload.get("name") if isinstance(payload.get("name"), str) else None
    allowed, answer = permitted(ctx, "complete", {
        "chore_id": chore_id, "name": name, "notes": None,
    }, f"Marcar como hecha «{name}» en Donetick" if name else "Marcar una tarea como hecha en Donetick")
    if not allowed:
        return answer
    config = read_config(ctx.config)
    perform_complete(config, chore_id, None)
    refresh_quietly(ctx, config)
    said = f"Hecha: «{name}»" if name else f"Tarea {chore_id} marcada como hecha"
    return {"done": said + "."}


def action_new(ctx, payload):
    text = " ".join(str(payload.get("text") or "").split())
    if not text:
        return {
            "done": "Escribe el nombre de la tarea; por ejemplo, «Regar las plantas mañana 18:00».",
            "created": False,
        }
    config = read_config(ctx.config)
    now_local, tz = now_in(config)
    name, due_date, due_time, frequency = parse_command_text(text, now_local, tz)
    if not name:
        return {"done": "Falta el nombre de la tarea.", "created": False}
    clock = due_time.strftime("%H:%M") if due_time else None
    allowed, answer = permitted(ctx, "create", {
        "name": name, "due": due_date.isoformat() if due_date else None,
        "time": clock, "frequency": frequency, "description": None,
    }, f"Crear la tarea «{name}» en Donetick")
    if not allowed:
        return answer
    result = perform_create(config, name, {
        "name": name, "due": due_date.isoformat() if due_date else None,
        "time": clock, "frequency": frequency,
    })
    refresh_quietly(ctx, config)
    return {
        "done": f"Tarea creada en Donetick: «{name}»" + due_suffix(result),
        "chore_id": result["id"],
    }


# --- permiso y aprobaciones ---


def permitted(ctx, kind, fields, summary):
    """``(True, None)`` si se puede actuar ya; si no, ``(False, respuesta)``."""
    verdict = ctx.gate(CLASS).verdict
    if verdict == "allow":
        return True, None
    if verdict == "deny":
        what = "marcar tareas como hechas en Donetick" if kind == "complete" else "crear tareas en Donetick"
        return False, {
            "done": f"No he tocado Donetick: el plugin no tiene permiso para {what}. "
                    "El dueño puede dárselo en Ajustes, en el plugin.",
            "done_work": False,
        }
    payload = {
        "kind": kind,
        "chore_id": fields.get("chore_id"),
        "name": fields.get("name"),
        "notes": fields.get("notes"),
        "due": fields.get("due"),
        "time": fields.get("time"),
        "frequency": fields.get("frequency"),
        "description": fields.get("description"),
    }
    node = ctx.request_approval(CLASS, summary, payload)
    if node:
        ctx.put_record("asks", {
            "kind": kind, "open": True,
            "chore_id": payload["chore_id"], "name": payload["name"],
            "notes": payload["notes"], "due": payload["due"],
            "time": payload["time"], "frequency": payload["frequency"],
            "description": payload["description"],
        }, record_id=node)
    return False, {
        "done": "Te he pedido permiso para tocar Donetick; cuando lo aceptes, lo haré.",
        "done_work": False,
    }


def approval_decided(ctx, payload):
    if payload.get("action_class") != CLASS:
        return None
    node_id = payload.get("node_id")
    verdict = payload.get("verdict")
    if not isinstance(node_id, str) or not node_id:
        return None
    record = find_ask(ctx, node_id)
    if record is None or not record.get("open"):
        return None
    ctx.put_record("asks", {**record, "open": False}, record_id=node_id)
    if verdict != "approved":
        return {"approved": False}
    config = read_config(ctx.config)
    if record["kind"] == "complete":
        perform_complete(config, record["chore_id"], record.get("notes"))
        refresh_quietly(ctx, config)
        return {"approved": True, "done": "Tarea de Donetick marcada como hecha."}
    if record["kind"] == "create":
        result = perform_create(config, record["name"], record)
        refresh_quietly(ctx, config)
        return {"approved": True, "done": f"Tarea creada en Donetick: «{record['name']}».", "chore_id": result["id"]}
    return {"approved": True}


def find_ask(ctx, node_id):
    for row in ctx.query_records("asks", limit=200):
        if row.id == node_id:
            return row.data
    return None


# --- Donetick ---


def read_config(config):
    base_url, token = config.get("base_url"), config.get("api_token")
    if not isinstance(base_url, str) or not isinstance(token, str):
        raise DonetickProblem(MISSING)
    base_url, token = base_url.strip(), token.strip()
    if not base_url or not token:
        raise DonetickProblem(MISSING)
    if not re.match(r"https?://[^/\s]+", base_url):
        raise DonetickProblem(BAD_URL)
    if "\n" in token or "\r" in token:
        raise DonetickProblem("El token de Donetick debe ser una sola línea de texto.")
    if base_url.endswith("/api/v1"):
        base_url = base_url[:-7]
    zone_name = config.get("timezone") if isinstance(config.get("timezone"), str) else None
    zone_name = (zone_name or "").strip() or "Europe/Madrid"
    try:
        tz = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("Europe/Madrid")
        zone_name = "Europe/Madrid"
    return {"base_url": base_url.rstrip("/"), "token": token, "tz": tz, "zone_name": zone_name}


def now_in(config):
    tz = config["tz"]
    now_local = datetime.now(UTC).astimezone(tz)
    return now_local, tz


def send(config, method, path, body=None, timeout=TIMEOUT_SECONDS):
    """``(código, respuesta)``: el JSON ya leído, o el texto de lo que dijo Donetick."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "secretkey": config["token"],
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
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
        raise DonetickProblem(TIMEOUT) from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise DonetickProblem(TIMEOUT) from None
        raise DonetickProblem(UNREACHABLE) from None
    except OSError:
        raise DonetickProblem(UNREACHABLE) from None
    if len(raw) > MAX_ANSWER:
        raise DonetickProblem("Donetick devolvió una respuesta demasiado grande para leerla.")
    text = raw.decode("utf-8", "replace")
    if code >= 300:
        return code, text
    if not text.strip():
        return code, None
    try:
        return code, json.loads(text)
    except ValueError:
        return code, text


def failure(code, answer):
    said = ""
    if isinstance(answer, dict):
        said = str(answer.get("error") or answer.get("message") or "")
    elif isinstance(answer, str):
        said = answer
    said = " ".join(said.split())[:MAX_SAID]
    low = said.lower()
    if code in (401, 403):
        return AUTH
    if code == 404:
        return NOT_FOUND
    if "not assigned" in low:
        return "Esa tarea de Donetick no está asignada a tu usuario."
    if "completion window" in low:
        return "Esa tarea de Donetick está fuera de su ventana para completarla."
    if code >= 500:
        return f"Donetick respondió con un error ({code}). Inténtalo de nuevo más tarde."
    if said:
        return f"Donetick rechazó la petición ({code}): {said}"
    return f"Donetick rechazó la petición ({code})."


def fetch_chores(config):
    code, answer = send(config, "GET", "/api/v1/chores/")
    if code >= 400:
        raise DonetickProblem(failure(code, answer))
    return chores_of(answer)


def chores_of(answer):
    if isinstance(answer, list):
        return [c for c in answer if isinstance(c, dict)]
    if isinstance(answer, dict):
        for key in ("res", "chores", "results", "items"):
            value = answer.get(key)
            if isinstance(value, list):
                return [c for c in value if isinstance(c, dict)]
    return []


def history_of(answer):
    if isinstance(answer, list):
        return [r for r in answer if isinstance(r, dict)]
    if isinstance(answer, dict):
        for key in ("res", "history", "results", "items"):
            value = answer.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
    return []


def parse_instant(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC)


def fetch_today(config):
    now_local, tz = now_in(config)
    today = now_local.date()
    today_rows, overdue_rows = [], []
    for chore in fetch_chores(config):
        if chore.get("isActive") is False:
            continue
        chore_id = chore.get("id")
        if not isinstance(chore_id, int):
            continue
        due = parse_instant(chore.get("nextDueDate"))
        if due is None:
            continue
        due_local = due.astimezone(tz)
        if due_local.date() > today:
            continue
        row = {
            "id": chore_id,
            "name": str(chore.get("name") or "Tarea").strip() or "Tarea",
            "due": due.isoformat().replace("+00:00", "Z"),
            "due_local": due_local.isoformat(timespec="minutes"),
            "frequency": chore.get("frequencyType"),
            "priority": chore.get("priority"),
        }
        if due_local.date() < today:
            row["overdue"] = True
            overdue_rows.append((due, row))
        else:
            row["overdue"] = False
            today_rows.append((due, row))
    overdue_rows.sort(key=lambda pair: pair[0])
    today_rows.sort(key=lambda pair: pair[0])
    return {
        "today": [row for _, row in today_rows],
        "overdue": [row for _, row in overdue_rows],
    }, now_local, tz


def completed_today(config, now_local, tz):
    try:
        code, answer = send(config, "GET", "/api/v1/chores/history?limit=1")
    except DonetickProblem:
        return 0
    if code >= 400:
        return 0
    today = now_local.date()
    count = 0
    for entry in history_of(answer):
        status = entry.get("status")
        if status not in (None, 0, 1, "completed"):
            continue  # skipped, pending approval or missed
        when = parse_instant(entry.get("performedAt") or entry.get("createdAt"))
        if when is not None and when.astimezone(tz).date() == today:
            count += 1
    return count


def perform_complete(config, chore_id, notes):
    body = {"completedTime": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")}
    if isinstance(notes, str):
        notes = notes.strip()
        if notes:
            body["notes"] = notes[:500]
    code, answer = send(config, "POST", f"/api/v1/chores/{int(chore_id)}/do", body)
    if code >= 400:
        raise DonetickProblem(failure(code, answer))
    return True


def perform_create(config, name, fields):
    frequency = fields.get("frequency")
    if frequency not in FREQUENCIES:
        frequency = "once"
    due_text = fields.get("due") if isinstance(fields.get("due"), str) else ""
    time_text = fields.get("time") if isinstance(fields.get("time"), str) else ""
    now_local, tz = now_in(config)
    due_local = resolve_due(due_text, time_text, frequency, now_local, tz)
    due_utc = due_local.astimezone(UTC).replace(microsecond=0)
    body = {
        "name": name[:200],
        "frequencyType": frequency,
        "frequency": 1,
        "nextDueDate": due_utc.isoformat().replace("+00:00", "Z"),
        "isRolling": frequency != "once",
        "assignStrategy": "keep_last_assigned",
    }
    if frequency != "once":
        body["frequencyMetadata"] = {
            "time": due_local.replace(microsecond=0).isoformat(),
            "timezone": config["zone_name"],
        }
    description = fields.get("description") if isinstance(fields.get("description"), str) else None
    if description and description.strip():
        body["description"] = description.strip()[:2000]
    code, answer = send(config, "POST", "/api/v1/chores/", body)
    if code >= 400:
        raise DonetickProblem(failure(code, answer))
    created_id = None
    if isinstance(answer, dict):
        for key in ("id", "chore_id", "choreId"):
            if isinstance(answer.get(key), int):
                created_id = answer[key]
                break
        if created_id is None and isinstance(answer.get("res"), dict):
            value = answer["res"].get("id")
            if isinstance(value, int):
                created_id = value
        if created_id is None and isinstance(answer.get("res"), int):
            created_id = answer["res"]
    return {"id": created_id, "due_local": due_local.isoformat(timespec="minutes"), "frequency": frequency}


def due_suffix(result):
    if result.get("id") is None:
        return "."
    due = result.get("due_local")
    when = ""
    if isinstance(due, str):
        try:
            local = datetime.fromisoformat(due)
            when = f", para el {local.day} {MONTHS[local.month - 1]} a las {local.strftime('%H:%M')}"
        except ValueError:
            when = ""
    return f"{when}."


def resolve_due(due_text, time_text, frequency, now_local, tz):
    """Convierte la fecha y hora que dio el dueño (locales) en un instante con su zona."""
    text = (due_text or "").strip()
    day = None
    embedded_time = None
    if text:
        low = text.lower()
        today = now_local.date()
        if low in ("hoy",):
            day = today
        elif low in ("mañana", "manana"):
            day = today + timedelta(days=1)
        elif low in ("pasado mañana", "pasado manana"):
            day = today + timedelta(days=2)
        elif low in WEEKDAYS:
            target = WEEKDAYS[low]
            ahead = (target - today.weekday()) % 7
            day = today + timedelta(days=ahead or 7)
        else:
            normalized = text.replace(" ", "T")
            try:
                when = datetime.fromisoformat(normalized[:-1] + "+00:00"
                                              if normalized.endswith("Z") else normalized)
            except ValueError:
                when = None
            if when is not None and when.tzinfo is not None:
                local = when.astimezone(tz)
                return local.replace(microsecond=0)
            try:
                if "T" in normalized:
                    bits = normalized.split("T", 1)
                    day = datetime.strptime(bits[0], "%Y-%m-%d").date()
                    try:
                        parsed = datetime.strptime(bits[1][:5], "%H:%M").time()
                        embedded_time = parsed
                    except ValueError:
                        embedded_time = None
                else:
                    day = datetime.strptime(text, "%Y-%m-%d").date()
            except ValueError:
                day = None
    if day is None:
        day = now_local.date()
    clock = parse_clock(time_text) or embedded_time
    if clock is None:
        clock = dtime(23, 59) if frequency == "once" else dtime(9, 0)
    due_local = datetime.combine(day, clock, tzinfo=tz)
    if day == now_local.date() and due_local <= now_local:
        if not text and not time_text and not clock == dtime(23, 59):
            due_local += timedelta(days=1)
        elif frequency != "once" and due_local <= now_local and (not text or text.lower() == "hoy"):
            due_local += timedelta(days=1)
    return due_local


def parse_clock(text):
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r"\s*([01]?\d|2[0-3])(?::([0-5]\d))?\s*", text)
    if not match:
        return None
    return dtime(int(match.group(1)), int(match.group(2) or 0))


def parse_command_text(text, now_local, tz):
    """«Regar plantas mañana 18:00» -> (nombre, día, hora, frecuencia)."""
    raw = " ".join(text.split())
    frequency = "once"
    phrases = (
        (r"\b(todos los días|todos los dias|cada día|cada dia)\b", "daily"),
        (r"\b(todas las semanas|cada semana)\b", "weekly"),
        (r"\b(todos los meses|cada mes)\b", "monthly"),
        (r"\b(todos los años|todos los anos|cada año|cada ano)\b", "yearly"),
    )
    for pattern, kind in phrases:
        if re.search(pattern, raw, re.IGNORECASE):
            raw = re.sub(pattern, " ", raw, flags=re.IGNORECASE)
            frequency = kind
            break
    due_date = None
    due_time = None
    date_patterns = (
        (r"\b(\d{4}-\d{2}-\d{2})\b", "iso"),
        (r"\b(pasado mañana|pasado manana)\b", "pasado"),
        (r"\b(mañana|manana)\b", "manana"),
        (r"\b(hoy)\b", "hoy"),
        (r"\b(lunes|martes|miércoles|miercoles|jueves|viernes|sábado|sabado|domingo)\b", "weekday"),
    )
    for pattern, kind in date_patterns:
        match = re.search(pattern, raw, re.IGNORECASE)
        if not match:
            continue
        token = match.group(1).lower()
        today = now_local.date()
        if kind == "iso":
            try:
                due_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
        elif kind == "pasado":
            due_date = today + timedelta(days=2)
        elif kind == "manana":
            due_date = today + timedelta(days=1)
        elif kind == "hoy":
            due_date = today
        else:
            target = WEEKDAYS[token]
            ahead = (target - today.weekday()) % 7
            due_date = today + timedelta(days=ahead or 7)
        raw = (raw[: match.start()] + " " + raw[match.end():]).strip()
        raw = re.sub(r"\s+", " ", raw)
        break
    time_match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b|\b([01]?\d|2[0-3])h\b", raw, re.IGNORECASE)
    if time_match:
        if time_match.group(1) is not None:
            hour, minute = int(time_match.group(1)), int(time_match.group(2))
        else:
            hour, minute = int(time_match.group(3)), 0
        due_time = dtime(hour, minute)
        raw = (raw[: time_match.start()] + " " + raw[time_match.end():]).strip()
        raw = re.sub(r"\s+", " ", raw)
    name = raw.strip(" ,.-:;").strip()
    name = re.sub(r"\s+", " ", name)
    name = re.sub(r"(?:\s+(?:a las|al las|de las|por la|de la|a la))$", "", name, flags=re.IGNORECASE).strip()
    return name[:200], due_date, due_time, frequency


# --- la tarjeta de Home ---


def refresh_home(ctx):
    if not ctx.config.get("base_url") or not ctx.config.get("api_token"):
        return None
    config = read_config(ctx.config)
    return publish_today(ctx, config)


def refresh_quietly(ctx, config):
    try:
        publish_today(ctx, config)
    except Exception:
        pass  # la escritura ya está hecha; el siguiente cron vuelve a dibujar la tarjeta


def publish_today(ctx, config):
    items, now_local, tz = fetch_today(config)
    completed = completed_today(config, now_local, tz)
    today, overdue = items["today"], items["overdue"]
    summary_parts = []
    if today:
        summary_parts.append(f"{len(today)} hoy")
    if overdue:
        summary_parts.append(f"{len(overdue)} vencida" if len(overdue) == 1 else f"{len(overdue)} vencidas")
    if completed:
        summary_parts.append("1 hecha hoy" if completed == 1 else f"{completed} hechas hoy")
    rows = []
    for chore in [*overdue, *today][:30]:
        due_local = datetime.fromisoformat(chore["due_local"])
        rows.append({
            "title": chore["name"],
            "caption": due_caption(due_local, now_local),
            "check": {
                "label": "Marcar como hecha",
                "action": {"event": {
                    "name": f"{PLUGIN}.do", "context": {"id": chore["id"], "name": chore["name"]},
                }},
            },
            "doneLabel": "Hecha",
        })
    head = {"id": "head", "component": "Text", "variant": "title", "text": "Tareas de hoy"}
    children = ["head"]
    components = [{"id": "root", "component": "Column", "children": children, "gap": "small"}, head]
    if summary_parts:
        components.append({"id": "summary", "component": "Text", "variant": "caption", "tone": "muted",
                           "text": " · ".join(summary_parts)})
        children.append("summary")
    if rows:
        components.append({"id": "chores", "component": "List", "items": rows,
                           **({"showFirst": 6} if len(rows) > 6 else {})})
        children.append("chores")
        if len(today) + len(overdue) > 30:
            components.append({"id": "more", "component": "Text", "variant": "caption", "tone": "muted",
                               "text": f"y {len(today) + len(overdue) - 30} más"})
            children.append("more")
    else:
        components.append({"id": "empty", "component": "Text", "tone": "muted",
                           "text": "No hay tareas pendientes para hoy."})
        children.append("empty")
    ctx.publish_surface("glance", components, surface_id=SURFACE_ID)
    return {"today": len(today), "overdue": len(overdue), "completed_today": completed}


def due_caption(due_local, now_local):
    day, today = due_local.date(), now_local.date()
    clock = due_local.strftime("%H:%M")
    has_time = not (due_local.hour == 0 and due_local.minute == 0)
    if day == today:
        return "Hoy" + (f" · {clock}" if has_time else "")
    if day == today - timedelta(days=1):
        return "Vencida · ayer" + (f" · {clock}" if has_time else "")
    return f"Vencida · {day.day} {MONTHS[day.month - 1]}" + (f" · {clock}" if has_time else "")


# --- la comprobación de la página de ajustes ---

NO_ADDRESS = "Escribe la dirección donde abres Donetick, por ejemplo http://192.168.1.20:2021."
NO_TOKEN = "Escribe un token de larga duración de Donetick. Se crea en Donetick, en Ajustes › API."
ONE_LINE = "El token de Donetick es una sola línea: cópialo otra vez, sin saltos."
TOKEN_REFUSED = (
    "Donetick no acepta este token. Crea otro de larga duración en Donetick, en Ajustes › API;"
    " el de la sesión no vale."
)
NOTHING = (
    "En esta dirección no responde nada, o no es Donetick. Revisa la dirección donde lo abres y"
    " que esté en marcha. Si Gluos va en Docker, «localhost» no es tu ordenador."
)
NO_ZONE = "No conozco esa zona horaria. Escribe una como Europe/Madrid o America/Mexico_City."


def check(ctx):
    """La comprobación de la página de ajustes (PST.13): una parte, la del grupo ``donetick``,
    con una llamada barata (``GET /api/v1/chores/``, lo que el plugin ya lee) y poco tiempo de
    espera, y un problema bajo el ajuste que falla. Donetick no dice a quién pertenece un token,
    así que dice cuántas tareas hay. Solo lee, y sus palabras nunca llevan el token ni la
    dirección."""
    part = {"id": "donetick", "title": "Donetick", "ok": False}
    config = ctx.config
    problems = []
    zone = config.get("timezone")
    if isinstance(zone, str) and zone.strip():
        try:
            ZoneInfo(zone.strip())
        except (ZoneInfoNotFoundError, ValueError):
            problems.append({"key": "timezone", "message": NO_ZONE})
    base_url, token = config.get("base_url"), config.get("api_token")
    if not isinstance(base_url, str) or not base_url.strip():
        return {"parts": [{**part, "says": "Sin dirección"}],
                "problems": [{"key": "base_url", "message": NO_ADDRESS}, *problems]}  # fmt: skip
    if not isinstance(token, str) or not token.strip():
        return {"parts": [{**part, "says": "Sin token"}],
                "problems": [{"key": "api_token", "message": NO_TOKEN}, *problems]}  # fmt: skip
    if "\n" in token.strip() or "\r" in token.strip():
        return {"parts": [{**part, "says": "El token no vale"}],
                "problems": [{"key": "api_token", "message": ONE_LINE}, *problems]}  # fmt: skip
    nothing = {"parts": [{**part, "says": "No responde"}],
               "problems": [{"key": "base_url", "message": NOTHING}, *problems]}  # fmt: skip
    try:
        code, answer = send(read_config(config), "GET", "/api/v1/chores/", timeout=CHECK_TIMEOUT)
    except Fenced:
        return {"parts": [{**part, "says": "Gluos no le deja llegar a tu red: permítela aquí"}],
                "problems": problems}  # fmt: skip
    except DonetickProblem:  # nada responde, o no a tiempo
        return nothing
    if code in (401, 403):
        refused = {"key": "api_token", "message": TOKEN_REFUSED}
        return {"parts": [{**part, "says": "No acepta el token"}], "problems": [refused, *problems]}
    keys = ("res", "chores", "results", "items")
    listed = isinstance(answer, list) or (
        isinstance(answer, dict) and any(isinstance(answer.get(k), list) for k in keys)
    )
    if code == 404 or (code < 300 and not listed):
        return nothing  # no hay esa ruta, o responde algo que no es su lista: no es Donetick
    if code >= 300:  # ocupado o fallando: no es culpa de ningún ajuste
        return {"parts": [{**part, "says": "Responde con un error: prueba en un rato"}],
                "problems": problems}  # fmt: skip
    count = len(chores_of(answer))
    said = f"Conectado · {count} tarea{'' if count == 1 else 's'}"
    return {"parts": [{**part, "ok": True, "says": said}], "problems": problems}
