"""BookOrbit + Hardcover: one reading shelf for the assistant.

BookOrbit keeps the EPUB library, reading progress, highlights, journal entries and bookmarks
(the KOReader/Web sync). Hardcover keeps the catalogue, statuses, ratings, lists and reading
journal. This connector reads both, merges them on the book's Hardcover id (or title), and lets
the assistant search, show cards, read notes and words, check progress, add books to lists and
update Hardcover status/progress.

No model calls. BookOrbit is reached on the owner's network (``local_network`` in the manifest)
at ``ctx.config['bookorbit_url']`` with an API key (``Bearer``). Hardcover's GraphQL endpoint is
public and needs the owner's API token. Only Hardcover writes are gated, under
``external:hardcover_write``; reads change nothing.
"""

import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date

PLUGIN = "bookorbit-hardcover"
SURFACE_HOME = f"plugin:{PLUGIN}:glance"
WRITE_CLASS = "hardcover_write"
HARDCOVER_GRAPHQL = "https://api.hardcover.app/v1/graphql"
TIMEOUT = 10
MENTION_TIMEOUT = 1.4
CHECK_TIMEOUT = 6  # each service, asked side by side: the check stays well under the server's 15 s
OPTIONS_TIMEOUT = 8
OPTIONS_MAX = 200  # the server's most choices in one answer
MAX_BYTES = 6_000_000
PER_PAGE_MAX = 50
# What the settings page's check says when BookOrbit is reached and neither address nor key is at fault.
BO_KEYS_OFF = "Tiene las claves de API desactivadas: actívalas en BookOrbit"
BO_NO_NETWORK = "Gluos no le deja llegar a tu red local: enciende el permiso de red del plugin"
BO_NO_REASON = "Rechaza la petición sin decir por qué: enciende el permiso de red local del plugin y revisa la clave"
DEFAULT_LIST = "Want to read"  # the manifest's default of default_list, for a config that lacks it
HIDE = "hide-book"
HIDE_LABEL = "Ocultar de «Leyendo ahora»"
HIDDEN_MAX, HIDDEN_ITEM_MAX = 50, 200  # hidden_books' maxItems and items.maxLength

STATUS_NAMES = {
    1: "Quiero leer",
    2: "Leyendo",
    3: "Leído",
    4: "En pausa",
    5: "Sin terminar",
    6: "Ignorado",
}
STATUS_IDS = {
    "want_to_read": 1,
    "reading": 2,
    "read": 3,
    "paused": 4,
    "dnf": 5,
    "ignored": 6,
}
STATUS_ALIASES = {
    "want-to-read": "want_to_read", "wtr": "want_to_read", "quiero leer": "want_to_read",
    "currently-reading": "reading", "cr": "reading", "leyendo": "reading",
    "read": "read", "leido": "read", "leído": "read",
    "paused": "paused", "en pausa": "paused",
    "did-not-finish": "dnf", "sin terminar": "dnf",
    "ignored": "ignored", "ignorado": "ignored",
}  # fmt: skip
STATUS_ORDER = {v: k for k, v in STATUS_NAMES.items()}
SHELF_LIST_ALIASES = {
    "want to read", "want to-read", "want_to_read", "want-to-read", "wtr",
    "quiero leer", "por leer", "quiero-leer", "por-leer",
}


class ReadingError(Exception):
    """Something the owner can fix (settings, a service down) or a looked-up thing missing."""

    for_owner = True


class MissingConfig(ReadingError):
    pass


class NotFound(ReadingError):
    pass


class Unreachable(ReadingError):
    """Nothing answered at the address, or what answered is not the service (not JSON)."""


class KeyRefused(ReadingError):
    """The service answered and refused the key or token."""


class Blocked(ReadingError):
    """The service, or Gluos before it, stops the plugin for a reason the owner can fix that is
    neither the address nor the key; ``says`` is the short line the settings page's check shows."""

    def __init__(self, message, says):
        super().__init__(message)
        self.says = says


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def handle(ctx, trigger, payload):
    kind = trigger.get("type")
    if kind == "check":  # settings typed or saved, under check: read only, nothing saved
        return check(ctx)
    if kind == "options":
        payload = payload or {}
        return options(ctx, payload.get("setting"), _clean(payload.get("query")))
    _hidden_as_rows(ctx)
    if kind == "mentions":
        return mentions(ctx, payload or {})
    if kind == "block":
        return draw_block(ctx, payload or {})
    if kind == "action":
        if trigger.get("id") == "add-to-list":
            return writing_add_to_list(ctx, payload or {})
        if trigger.get("id") == HIDE:
            return hide_book(ctx, payload or {})
        return None
    if kind == "cron":
        return sync_home(ctx)
    if kind == "tool":
        return dispatch_tool(ctx, trigger.get("name"), payload or {})
    return None


def dispatch_tool(ctx, tool, payload):
    reads = {
        "status": tool_status,
        "search": tool_search,
        "book": tool_book,
        "progress": tool_progress,
        "notes": tool_notes,
        "words": tool_words,
        "lists": tool_lists,
    }
    writes = {
        "add_to_list": tool_add_to_list,
        "set_status": tool_set_status,
        "update_progress": tool_update_progress,
        "log_journal": tool_log_journal,
    }
    if tool in reads:
        return reads[tool](ctx, payload)
    if tool in writes:
        if ctx.gate(WRITE_CLASS).verdict != "allow":
            return {
                "done": "No cambié nada en Hardcover: la escritura está apagada o pide permiso en Autonomía",
                "changed": False,
            }
        return writes[tool](ctx, payload)
    raise ReadingError("Esa herramienta no existe en este plugin")


# --- HTTP and configuration ---


def _clean(value):
    return " ".join(str(value or "").split())


def _trim(value, limit):
    text = _clean(value)
    return text[: limit - 1].rstrip() + "…" if len(text) > limit else text


def _first(value):
    if isinstance(value, list):
        return next((item for item in value if isinstance(item, dict)), None)
    return value if isinstance(value, dict) else None


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _as_float(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _percent_from_fraction(value):
    number = _as_float(value)
    if number is None:
        return None
    return round(max(0.0, min(100.0, number * 100.0)), 1)


def _percent_bookorbit(value):
    number = _as_float(value)
    if number is None:
        return None
    return round(max(0.0, min(100.0, number)), 1)


def _join(parts, sep=" · "):
    return sep.join(part for part in parts if part)


def _date_part(value):
    text = _clean(value)
    return text[:10] if text else ""


MONTHS_ES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def _date_es(value):
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", _clean(value))
    if not match:
        return ""
    year, month, day = (int(part) for part in match.groups())
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return ""
    return f"{day} {MONTHS_ES[month - 1]} {year}"


def _hidden_saved(ctx):
    """hidden_books as rows, the owner's words as saved: a list since 0.4.0, before it one text
    with the books separated by commas (or semicolons or lines)."""
    raw = ctx.config.get("hidden_books")
    if isinstance(raw, list):
        return [_clean(term) for term in raw if isinstance(term, str) and _clean(term)]
    text = str(raw or "")
    return [_clean(term) for term in re.split(r"[,;\n]+", text) if _clean(term)]


def _hidden_as_rows(ctx):
    """Once: rewrite a hidden_books saved as text (before 0.4.0) as the list of rows the Settings
    page draws, every book kept. Until it is saved the text is still read, so a failed save hides
    nothing less."""
    raw = ctx.config.get("hidden_books")
    if raw is None or isinstance(raw, list):
        return
    rows = [_trim(term, HIDDEN_ITEM_MAX) for term in _hidden_saved(ctx)][:HIDDEN_MAX]
    try:
        ctx.set_config("hidden_books", rows)
    except Exception:
        pass


def _hidden_terms(ctx, saved=None):
    terms = _hidden_saved(ctx) if saved is None else saved
    return [term.casefold() for term in terms if term]


def _is_hidden_item(item, hidden):
    """Whether a row of hidden_books hides ``item``: a row that is a number is a BookOrbit id and
    hides that book alone (or a book whose whole title it is, as «1984»); any other row is a title,
    or part of one, as the owner typed it before 0.5.0."""
    if not hidden or not isinstance(item, dict):
        return False
    title = _clean(item.get("title")).casefold()
    bo_id = _as_int(item.get("bookorbit_id"))
    for term in hidden:
        if term.isdigit():
            if (bo_id is not None and int(term) == bo_id) or term == title:
                return True
        elif term in title:
            return True
    return False


def _bo_config(ctx):
    raw = _clean(ctx.config.get("bookorbit_url")).rstrip("/")
    key = str(ctx.config.get("bookorbit_api_key") or "").strip()
    if not raw or not key:
        raise MissingConfig("Faltan la dirección o la clave de API de BookOrbit en los ajustes del plugin")
    if not re.match(r"^https?://", raw):
        raise MissingConfig("La dirección de BookOrbit en los ajustes del plugin no es válida")
    if raw.endswith("/api/v1"):
        raw = raw[: -len("/api/v1")]
    return raw, key


def _hc_config(ctx):
    token = str(ctx.config.get("hardcover_token") or "").strip()
    if not token:
        raise MissingConfig("Falta el token de API de Hardcover en los ajustes del plugin")
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _has_hc(ctx):
    return bool(str(ctx.config.get("hardcover_token") or "").strip())


def _decode_json(raw, service):
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        raise Unreachable(f"{service} respondió con algo que no es JSON") from None


def _open_json(url, method, headers, body=None, timeout=TIMEOUT, service="El servicio"):
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers = {**headers, "Content-Type": "application/json"}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES)
    except urllib.error.HTTPError as error:
        raise error
    except (urllib.error.URLError, TimeoutError, OSError):
        if service == "BookOrbit":
            raise Unreachable(
                "No se pudo conectar con BookOrbit; revisa la dirección, que esté encendido y que Gluos tenga permiso para redes locales"
            ) from None
        raise Unreachable("No se pudo conectar con Hardcover; inténtalo de nuevo en un rato") from None
    return _decode_json(raw.decode("utf-8", "replace"), service)


def _http_error_detail(error):
    """A short, safe description of a refused request (no keys, no address)."""
    try:
        raw = error.read(1200)
        body = raw.decode("utf-8", "replace") if raw else ""
    except Exception:
        body = ""
    try:
        answer = json.loads(body) if body else {}
    except ValueError:
        answer = None
    if isinstance(answer, dict):
        code = _clean(answer.get("errorCode") or answer.get("code"))
        message = _clean(answer.get("message") or answer.get("error"))
        return _join([part for part in (code, message) if part], ": ")[:220]
    if answer is None and body:
        return _strip_html(body)[:160]
    return ""


def bo_request(ctx, method, path, body=None, query=None, allow_404=False, timeout=TIMEOUT):
    base, key = _bo_config(ctx)
    address = base + "/api/v1" + path
    if query:
        address += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "Gluos/1.0"}
    try:
        return _open_json(address, method, headers, body=body, timeout=timeout, service="BookOrbit")
    except urllib.error.HTTPError as error:
        detail = _http_error_detail(error)
        suffix = f" ({detail})" if detail else ""
        if error.code == 404:
            if allow_404:
                return None
            raise NotFound("BookOrbit no encontró lo que se pedía") from None
        if error.code == 401:
            raise KeyRefused("BookOrbit rechazó la clave de API" + suffix) from None
        if error.code == 403:
            lowered = detail.casefold()
            if "api_key_route_forbidden" in lowered:
                raise ReadingError("BookOrbit no permite esa consulta con una clave de API; usa las lecturas por libro de este plugin") from None
            if "api_keys_disabled" in lowered:
                raise Blocked("Las claves de API están desactivadas en ese BookOrbit", BO_KEYS_OFF) from None
            if any(word in lowered for word in ("network", "local", "fence", "permission")):
                raise Blocked("Gluos no permite que el plugin llegue a la red local; enciende el permiso de red en la página del plugin" + suffix, BO_NO_NETWORK) from None
            if not detail:
                raise Blocked("BookOrbit rechazó la petición sin explicar por qué; si BookOrbit está en tu red, enciende el permiso de red local del plugin y revisa la clave de API", BO_NO_REASON) from None
            raise KeyRefused("BookOrbit rechazó la consulta: revisa la clave de API y sus permisos" + suffix) from None
        if error.code == 429:
            raise ReadingError("BookOrbit pidió esperar: demasiadas peticiones seguidas") from None
        raise ReadingError(f"BookOrbit respondió con el error {error.code}" + suffix) from None


def hc_query(ctx, query, variables=None, timeout=TIMEOUT):
    token = _hc_config(ctx)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "Gluos/1.0",
    }
    body = {"query": query, "variables": variables or {}}
    try:
        answer = _open_json(HARDCOVER_GRAPHQL, "POST", headers, body=body, timeout=timeout, service="Hardcover")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise KeyRefused("Hardcover rechazó el token de API de los ajustes del plugin") from None
        if error.code == 429:
            raise ReadingError("Hardcover pidió esperar: demasiadas peticiones seguidas") from None
        raise ReadingError(f"Hardcover respondió con el error {error.code}") from None
    if not isinstance(answer, dict):
        raise ReadingError("Hardcover respondió con algo inesperado")
    errors = answer.get("errors")
    if errors:
        first = errors[0] if isinstance(errors, list) and errors else {}
        said = _clean(first.get("message") if isinstance(first, dict) else first)
        if re.search(r"(?i)jwt|token|unauthori[sz]ed|authenticat", said):  # a refused token answers 200
            raise KeyRefused("Hardcover rechazó el token de API de los ajustes del plugin")
        raise ReadingError("Hardcover rechazó la consulta" + (f": {said[:160]}" if said else ""))
    data = answer.get("data")
    if not isinstance(data, dict):
        raise ReadingError("Hardcover no devolvió datos")
    return data


# --- Hardcover queries ---


SEARCH_HC = """
query ($q: String!, $type: String!, $per_page: Int!, $page: Int!) {
  search(query: $q, query_type: $type, per_page: $per_page, page: $page) { results }
}
"""

BOOK_HC = """
query ($id: Int!) {
  books_by_pk(id: $id) {
    id title subtitle slug description release_year pages rating ratings_count users_count
    cached_contributors cached_image cached_tags
  }
  me {
    user_books(where: {book_id: {_eq: $id}}, limit: 1) {
      id status_id rating private_notes review_markdown date_added last_read_date
      user_book_reads(order_by: {started_at: desc}, limit: 5) {
        id started_at finished_at progress progress_pages edition_id
      }
      reading_journals(order_by: {created_at: desc}, limit: 20) {
        id entry event action_at created_at
      }
    }
  }
}
"""

MY_BOOKS_HC = """
query ($limit: Int!, $offset: Int!, $where: user_books_bool_exp) {
  me {
    user_books(limit: $limit, offset: $offset, order_by: {updated_at: desc}, where: $where) {
      id status_id rating private_notes date_added last_read_date
      book { id title slug release_year pages rating cached_contributors cached_image }
      user_book_reads(order_by: {started_at: desc}, limit: 1) {
        progress progress_pages started_at finished_at
      }
    }
  }
}
"""

LISTS_HC = """
{
  me {
    id username
    lists(order_by: {updated_at: desc}) {
      id name description books_count public ranked slug privacy_setting_id
    }
  }
}
"""

LIST_ONE_HC = """
query ($id: Int!, $book_id: Int!) {
  lists_by_pk(id: $id) {
    id name books_count
    list_books(where: {book_id: {_eq: $book_id}}) { id book { id title } }
  }
}
"""

INSERT_LIST_HC = """
mutation ($object: ListInput!) {
  insert_list(object: $object) { id errors list { name slug } }
}
"""

INSERT_LIST_BOOK_HC = """
mutation ($object: ListBookInput!) {
  insert_list_book(object: $object) { id list_book { book { id title } } }
}
"""

FIND_USER_BOOK_HC = """
query ($book_id: Int!) {
  me {
    user_books(where: {book_id: {_eq: $book_id}}, limit: 1) {
      id status_id rating
      user_book_reads(order_by: {started_at: desc}, limit: 1) { id }
    }
  }
}
"""

INSERT_USER_BOOK_HC = """
mutation ($object: UserBookCreateInput!) {
  insert_user_book(object: $object) { id error }
}
"""

UPDATE_USER_BOOK_HC = """
mutation ($id: Int!, $object: UserBookUpdateInput!) {
  update_user_book(id: $id, object: $object) { id error }
}
"""

INSERT_READ_HC = """
mutation ($user_book_id: Int!, $user_book_read: DatesReadInput!) {
  insert_user_book_read(user_book_id: $user_book_id, user_book_read: $user_book_read) { id error }
}
"""

UPDATE_READ_HC = """
mutation ($id: Int!, $object: DatesReadInput!) {
  update_user_book_read(id: $id, object: $object) { id error }
}
"""

INSERT_JOURNAL_HC = """
mutation ($object: ReadingJournalCreateType!) {
  insert_reading_journal(object: $object) { id errors }
}
"""


def _hc_me(data):
    return _first(data.get("me")) or {}


def _hc_current_reading(ctx, limit=5, timeout=TIMEOUT):
    hidden = _hidden_terms(ctx)
    ask = max(1, limit + len(hidden))
    data = hc_query(ctx, MY_BOOKS_HC, {"limit": ask, "offset": 0, "where": {"status_id": {"_eq": 2}}}, timeout)
    rows = _hc_me(data).get("user_books")
    items = [_hc_row_to_item(row) for row in (rows or []) if isinstance(row, dict)]
    return [item for item in items if not _is_hidden_item(item, hidden)][:limit]


def _hc_my_books(ctx, status_id, limit=20):
    where = {"status_id": {"_eq": status_id}} if status_id else {}
    data = hc_query(ctx, MY_BOOKS_HC, {"limit": limit, "offset": 0, "where": where})
    return _hc_me(data).get("user_books") or []


def _hc_book_by_id(ctx, book_id, timeout=TIMEOUT):
    data = hc_query(ctx, BOOK_HC, {"id": int(book_id)}, timeout)
    row = data.get("books_by_pk")
    if not isinstance(row, dict):
        raise NotFound(f"Hardcover no tiene el libro {book_id}")
    state = None
    user_books = _hc_me(data).get("user_books") or []
    if user_books and isinstance(user_books[0], dict):
        state = user_books[0]
    return _parse_hc_book(row, state)


def _hc_search(ctx, query, limit=8, timeout=TIMEOUT):
    data = hc_query(ctx, SEARCH_HC, {"q": query, "type": "Book", "per_page": limit, "page": 1}, timeout)
    search = data.get("search") or {}
    results = search.get("results") if isinstance(search, dict) else None
    if isinstance(results, str):
        try:
            results = json.loads(results)
        except ValueError:
            results = []
    hits = results.get("hits") if isinstance(results, dict) else results
    found = []
    for hit in hits or []:
        doc = hit.get("document") if isinstance(hit, dict) else None
        if not isinstance(doc, dict) and isinstance(hit, dict):
            doc = hit
        if not isinstance(doc, dict):
            continue
        book_id = _as_int(doc.get("id"))
        if book_id is None:
            continue
        found.append(_parse_hc_search_doc(doc))
    return found


def _contributor_names(value):
    names = []
    if isinstance(value, str):
        return [value]
    for item in value or []:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name") or item.get("author") or item.get("title")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


def _hc_authors(row):
    for key in ("author_names", "authors", "cached_contributors"):
        names = _contributor_names(row.get(key))
        if names:
            return names
    return []


def _hc_image(row):
    image = row.get("cached_image") or row.get("image")
    if isinstance(image, str):
        return image
    if isinstance(image, dict):
        return image.get("url") or image.get("src")
    return None


def _hc_url(row):
    slug = _clean(row.get("slug"))
    return f"https://hardcover.app/books/{slug}" if slug else f"https://hardcover.app/books/{row.get('id')}"


def _parse_hc_search_doc(doc):
    return {
        "hardcover_id": _as_int(doc.get("id")),
        "title": _clean(doc.get("title")) or "Sin título",
        "authors": _hc_authors(doc),
        "year": _as_int(doc.get("release_year")),
        "rating": _as_float(doc.get("rating")),
        "ratings_count": _as_int(doc.get("ratings_count")),
        "users_count": _as_int(doc.get("users_count")),
        "slug": _clean(doc.get("slug")) or None,
        "cover_url": _hc_image(doc),
        "hardcover_url": _hc_url(doc),
        "subtitle": _clean(doc.get("subtitle")) or None,
        "pages": _as_int(doc.get("pages")),
        "description": _strip_html(doc.get("description")),
        "source": "hardcover",
    }


def _parse_hc_book(row, user_book=None):
    item = {
        "hardcover_id": _as_int(row.get("id")),
        "title": _clean(row.get("title")) or "Sin título",
        "subtitle": _clean(row.get("subtitle")) or None,
        "authors": _hc_authors(row),
        "year": _as_int(row.get("release_year")),
        "pages": _as_int(row.get("pages")),
        "rating": _as_float(row.get("rating")),
        "ratings_count": _as_int(row.get("ratings_count")),
        "users_count": _as_int(row.get("users_count")),
        "slug": _clean(row.get("slug")) or None,
        "cover_url": _hc_image(row),
        "description": _strip_html(row.get("description")),
        "hardcover_url": _hc_url(row),
        "source": "hardcover",
        "hardcover_state": _parse_hc_user_book(user_book) if isinstance(user_book, dict) else None,
    }
    return item


def _parse_hc_user_book(row):
    reads = [r for r in (row.get("user_book_reads") or []) if isinstance(r, dict)]
    latest = reads[0] if reads else {}
    journals = [
        {
            "id": j.get("id"),
            "text": _clean(j.get("entry")),
            "event": _clean(j.get("event")) or "note",
            "at": j.get("action_at") or j.get("created_at"),
        }
        for j in (row.get("reading_journals") or [])
        if isinstance(j, dict) and _clean(j.get("entry"))
    ]
    status_id = _as_int(row.get("status_id"))
    return {
        "user_book_id": _as_int(row.get("id")),
        "status_id": status_id,
        "status": STATUS_NAMES.get(status_id, "Sin estado"),
        "rating": _as_float(row.get("rating")),
        "private_notes": _clean(row.get("private_notes")) or None,
        "review": _clean(row.get("review_markdown")) or None,
        "date_added": _date_part(row.get("date_added")) or None,
        "last_read_date": _date_part(row.get("last_read_date")) or None,
        "progress_percent": _percent_from_fraction(latest.get("progress")),
        "progress_pages": _as_int(latest.get("progress_pages")),
        "started_at": _date_part(latest.get("started_at")) or None,
        "finished_at": _date_part(latest.get("finished_at")) or None,
        "journals": journals,
    }


def _strip_html(value):
    if not isinstance(value, str):
        return ""
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", value, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return _clean(html.unescape(text))


def _hc_row_to_item(row):
    book = row.get("book") if isinstance(row.get("book"), dict) else {}
    state = _parse_hc_user_book(row)
    item = _parse_hc_book(book, row)
    item["hardcover_state"] = state
    return item


# --- BookOrbit queries ---


def _bo_items(answer):
    if isinstance(answer, list):
        return [x for x in answer if isinstance(x, dict)]
    if isinstance(answer, dict):
        for key in ("items", "results", "books", "rows", "records"):
            if isinstance(answer.get(key), list):
                return [x for x in answer[key] if isinstance(x, dict)]
    return []


def _bo_card(ctx, row):
    status = row.get("readStatus") if isinstance(row.get("readStatus"), dict) else {}
    state = None
    if status or row.get("readingProgress") is not None or row.get("rating") is not None:
        state = {
            "status": status.get("status"),
            "status_label": _read_status_label(status.get("status")),
            "progress_percent": _percent_bookorbit(row.get("readingProgress")),
            "rating": _as_float(row.get("ratingExact") if row.get("ratingExact") is not None else row.get("rating")),
            "started_at": _date_part(status.get("startedAt")) or None,
            "finished_at": _date_part(status.get("finishedAt")) or None,
            "updated_at": row.get("updatedAt"),
        }
    book_id = _as_int(row.get("id"))
    return {
        "bookorbit_id": book_id,
        "bookorbit_url": _bo_read_url(ctx, book_id, row.get("files")) if book_id else None,
        "title": _clean(row.get("title")) or "Sin título",
        "authors": [str(a) for a in (row.get("authors") or []) if str(a).strip()],
        "year": _as_int(row.get("publishedYear")),
        "pages": _as_int(row.get("pageCount")),
        "rating": _as_float(row.get("ratingExact") if row.get("ratingExact") is not None else row.get("rating")),
        "hardcover_id": _as_int(row.get("hardcoverId")),
        "description": _clean(row.get("description")) or None,
        "subtitle": _clean(row.get("subtitle")) or None,
        "bookorbit_state": state,
        "source": "bookorbit",
    }


def _read_status_label(status):
    return {
        "unread": "Sin leer",
        "want_to_read": "Quiero leer",
        "reading": "Leyendo",
        "on_hold": "En pausa",
        "rereading": "Releyendo",
        "read": "Leído",
        "skimmed": "Hojeado",
        "abandoned": "Abandonado",
    }.get(status or "", "Sin estado")


def _bo_base_web(ctx):
    base, _ = _bo_config(ctx)
    return base


def _bo_url(ctx, book_id):
    return f"{_bo_base_web(ctx)}/books/{book_id}"


def _bo_file_for_reading(files):
    if not isinstance(files, list):
        return None
    rows = [f for f in files if isinstance(f, dict) and _as_int(f.get("id")) is not None]
    if not rows:
        return None

    def role(file):
        return _clean(file.get("role")).lower()

    def fmt(file):
        return _clean(file.get("format")).lower()

    primary = next((f for f in rows if role(f) == "primary" and fmt(f)), None)
    if primary is not None:
        return primary
    content = next((f for f in rows if role(f) == "content" and fmt(f)), None)
    if content is not None:
        return content
    return next((f for f in rows if fmt(f)), None) or rows[0]


def _bo_read_url(ctx, book_id, files=None):
    if not book_id:
        return None
    file = _bo_file_for_reading(files)
    if file is None:
        return _bo_url(ctx, book_id)
    fmt = _clean(file.get("format")).lower()
    if not fmt:
        return _bo_url(ctx, book_id)
    return f"{_bo_base_web(ctx)}/read/{int(book_id)}/{int(file['id'])}?format={fmt}"


def _bo_query_books(ctx, q=None, limit=10, in_progress=False, timeout=TIMEOUT):
    sort_field = "relevance" if q and not in_progress else "lastReadAt"
    payload = {
        "sort": [{"field": sort_field, "dir": "desc"}],
        "pagination": {"page": 0, "size": max(1, min(200, int(limit)))},
    }
    if q:
        payload["q"] = q
    if in_progress:
        payload["filter"] = {
            "type": "group",
            "join": "AND",
            "rules": [
                {
                    "type": "rule",
                    "field": "readStatus",
                    "operator": "includesAny",
                    "value": ["reading", "rereading"],
                }
            ],
        }
    answer = bo_request(ctx, "POST", "/books/query", body=payload, timeout=timeout)
    rows = _bo_items(answer)
    return [_bo_card(ctx, row) for row in rows]


def _bo_search_books(ctx, q, limit=10, timeout=TIMEOUT):
    try:
        return _bo_query_books(ctx, q=q, limit=limit, timeout=timeout)
    except ReadingError:
        answer = bo_request(ctx, "GET", "/books/search", query={"q": q, "limit": min(20, max(1, limit))}, timeout=timeout)
        rows = _bo_items(answer)
        return [_bo_card(ctx, row) for row in rows]


def _bo_book(ctx, book_id, timeout=TIMEOUT):
    answer = bo_request(ctx, "GET", f"/books/{int(book_id)}", timeout=timeout)
    if not isinstance(answer, dict):
        raise ReadingError("BookOrbit respondió algo inesperado al leer el libro")
    row = answer
    state = {}
    status = row.get("readStatus") if isinstance(row.get("readStatus"), dict) else {}
    if status:
        state["status"] = status.get("status")
        state["status_label"] = _read_status_label(status.get("status"))
        state["started_at"] = _date_part(status.get("startedAt")) or None
        state["finished_at"] = _date_part(status.get("finishedAt")) or None
    state["rating"] = _as_float(row.get("ratingExact") if row.get("ratingExact") is not None else row.get("rating"))
    state["personal_note"] = _clean(row.get("personalNote")) or None
    providers = row.get("providerIds") if isinstance(row.get("providerIds"), dict) else {}
    hc_id = _as_int(row.get("hardcoverId")) or _as_int(providers.get("hardcover"))
    progress = _bo_book_progress(ctx, book_id, timeout=timeout)
    if progress is not None:
        state["progress_percent"] = progress
    else:
        state["progress_percent"] = None
    state["last_read_at"] = _bo_last_read_at(ctx, book_id, timeout=timeout)
    authors = []
    for author in row.get("authors") or []:
        if isinstance(author, dict) and _clean(author.get("name")):
            authors.append(_clean(author.get("name")))
        elif isinstance(author, str) and author.strip():
            authors.append(author.strip())
    resolved_id = _as_int(row.get("id")) or int(book_id)
    return {
        "bookorbit_id": resolved_id,
        "bookorbit_url": _bo_read_url(ctx, resolved_id, row.get("files")),
        "title": _clean(row.get("title")) or "Sin título",
        "subtitle": _clean(row.get("subtitle")) or None,
        "authors": authors,
        "year": _as_int(row.get("publishedYear")),
        "pages": _as_int(row.get("pageCount")),
        "rating": _as_float(row.get("ratingExact") if row.get("ratingExact") is not None else row.get("rating")),
        "hardcover_id": hc_id,
        "description": _clean(row.get("description")) or None,
        "bookorbit_state": state,
        "source": "bookorbit",
    }


def _bo_book_progress(ctx, book_id, timeout=TIMEOUT):
    answer = bo_request(ctx, "GET", f"/books/{int(book_id)}/progress", allow_404=True, timeout=timeout)
    rows = _bo_items(answer)
    values = [_percent_bookorbit(row.get("percentage")) for row in rows]
    values = [v for v in values if v is not None]
    return max(values) if values else None


def _bo_last_read_at(ctx, book_id, timeout=TIMEOUT):
    if not book_id:
        return None
    try:
        answer = bo_request(
            ctx,
            "GET",
            f"/books/{int(book_id)}/sessions",
            query={"page": 1, "pageSize": 1, "sortBy": "startedAt", "sortDir": "desc"},
            timeout=timeout,
        )
    except ReadingError:
        return None
    stats = answer.get("stats") if isinstance(answer, dict) else None
    value = stats.get("lastReadAt") if isinstance(stats, dict) else None
    return value or None


def _add_bo_last_read(ctx, rows, timeout=TIMEOUT):
    if not rows:
        return

    def fill(row):
        book_id = row.get("bookorbit_id")
        state = row.get("bookorbit_state")
        if not book_id or not isinstance(state, dict):
            return
        state["last_read_at"] = _bo_last_read_at(ctx, book_id, timeout=timeout)

    with ThreadPoolExecutor(max_workers=min(5, len(rows))) as pool:
        list(pool.map(fill, rows))


def _bo_thumbnail(ctx, book_id, timeout=TIMEOUT):
    if not book_id:
        return None
    base, key = _bo_config(ctx)
    address = f"{base}/api/v1/books/{int(book_id)}/thumbnail"
    request = urllib.request.Request(
        address,
        headers={"Authorization": f"Bearer {key}", "Accept": "image/*", "User-Agent": "Gluos/1.0"},
        method="GET",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            data = response.read(MAX_BYTES)
            mime = _clean(response.headers.get_content_type()) or "image/jpeg"
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        return None
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    if not data or len(data) > 5_000_000:
        return None
    if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"):
        mime = "image/jpeg"
    return data, mime


def _save_cover(ctx, name, data, mime):
    try:
        return ctx.put_file(name, data, mime)
    except Exception:
        return None


def _remove_cover(ctx, name):
    try:
        ctx.delete_file(name)
    except Exception:
        pass


def _prepare_home_covers(ctx, items, limit=5):
    for index in range(limit):
        name = f"cover-{index + 1}"
        if index >= len(items):
            _remove_cover(ctx, name)
            continue
        item = items[index]
        cover = None
        if item.get("bookorbit_id"):
            thumb = _bo_thumbnail(ctx, item["bookorbit_id"])
            if thumb:
                cover = _save_cover(ctx, name, thumb[0], thumb[1])
        if not cover:
            external = _clean(item.get("cover_url"))
            if external.startswith("https://"):
                cover = external
        item["display_cover_url"] = cover


def _bo_reading(ctx, ask, timeout=TIMEOUT):
    """The books BookOrbit has in reading, the last read first, hidden ones included."""
    try:
        return _bo_query_books(ctx, limit=ask, in_progress=True, timeout=timeout)
    except (KeyRefused, Unreachable):
        raise
    except ReadingError:
        rows = _bo_query_books(ctx, limit=max(50, ask), timeout=timeout)
        return [
            row for row in rows
            if (row.get("bookorbit_state") or {}).get("status") in ("reading", "rereading")
            or 0 < ((row.get("bookorbit_state") or {}).get("progress_percent") or 0) < 100
        ]


def _bo_current_reading(ctx, limit=5, timeout=TIMEOUT, hidden=None):
    hidden = _hidden_terms(ctx, hidden)
    ask = max(1, limit + len(hidden))
    rows = _bo_reading(ctx, ask, timeout=timeout)
    rows = [row for row in rows if not _is_hidden_item(row, hidden)][:limit]
    _add_bo_last_read(ctx, rows, timeout=timeout)
    return rows


def _bo_annotations(ctx, book_id=None, query=None, limit=50, timeout=TIMEOUT):
    if book_id is not None:
        answer = bo_request(ctx, "GET", f"/books/{int(book_id)}/annotations", timeout=timeout)
        rows = _bo_items(answer)
    else:
        asked = {"pageSize": min(100, max(1, limit)), "sortBy": "createdAt", "sortDir": "desc", "status": "active"}
        if query:
            asked["search"] = query
        answer = bo_request(ctx, "GET", "/annotations", query=asked, timeout=timeout)
        rows = _bo_items(answer)
    return rows[:limit]


def _bo_bookmarks(ctx, book_id, timeout=TIMEOUT):
    answer = bo_request(ctx, "GET", f"/books/{int(book_id)}/bookmarks", timeout=timeout)
    return _bo_items(answer)


def _bo_journal(ctx, book_id, timeout=TIMEOUT):
    answer = bo_request(ctx, "GET", f"/books/{int(book_id)}/journal", query={"status": "active"}, timeout=timeout)
    return _bo_items(answer)


# --- merging the two services ---


def _same_title(left, right):
    norm = lambda value: re.sub(r"[^\w\s]", "", _clean(value).casefold())
    return bool(norm(left)) and norm(left) == norm(right)


def _merge_states(info, bo_state, hc_state):
    bo_state = bo_state if isinstance(bo_state, dict) else {}
    hc_state = hc_state if isinstance(hc_state, dict) else {}
    bo_progress = bo_state.get("progress_percent")
    hc_progress = hc_state.get("progress_percent")
    progress, source = None, None
    if bo_progress is not None and (bo_progress > 0 or hc_progress is None):
        progress, source = bo_progress, "bookorbit"
    elif hc_progress is not None:
        progress, source = hc_progress, "hardcover"
    info["progress_percent"] = progress
    info["progress_source"] = source
    return info


def book_info(ctx, title=None, hardcover_id=None, bookorbit_id=None, timeout=TIMEOUT):
    """Resolve one book in both services and merge what each knows."""
    hc_book = None
    bo_book = None
    hc_error = None
    bo_error = None

    if hardcover_id is not None:
        hc_book = _hc_book_by_id(ctx, int(hardcover_id), timeout=timeout)
    if bookorbit_id is not None:
        bo_book = _bo_book(ctx, int(bookorbit_id), timeout=timeout)

    title = _clean(title) or (hc_book or {}).get("title") or (bo_book or {}).get("title")

    if hc_book is None and bo_book is None and not title:
        raise ReadingError("Indica el título o el id de Hardcover o de BookOrbit del libro")

    if hc_book is not None and bo_book is None:
        try:
            candidates = _bo_search_books(ctx, hc_book["title"], limit=5, timeout=timeout)
            match = next((c for c in candidates if c.get("hardcover_id") == hc_book.get("hardcover_id")), None)
            if match is None:
                match = next((c for c in candidates if _same_title(c.get("title"), hc_book["title"])), None)
            bo_book = match
        except ReadingError as error:
            bo_error = error

    if bo_book is not None and hc_book is None and _has_hc(ctx):
        hc_id = bo_book.get("hardcover_id")
        try:
            if hc_id:
                hc_book = _hc_book_by_id(ctx, hc_id, timeout=timeout)
            else:
                q = _join([bo_book.get("title")] + (bo_book.get("authors") or [])[:1], " ")
                found = _hc_search(ctx, q, limit=5, timeout=timeout)
                if found:
                    hc_book = _hc_book_by_id(ctx, found[0]["hardcover_id"], timeout=timeout)
        except ReadingError as error:
            hc_error = error

    if hc_book is None and bo_book is None:
        if not title:
            raise ReadingError("No pude identificar el libro")
        hc_found = []
        bo_found = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_hc = pool.submit(lambda: _hc_search(ctx, title, limit=6, timeout=timeout)) if _has_hc(ctx) else None
            future_bo = pool.submit(lambda: _bo_search_books(ctx, title, limit=6, timeout=timeout))
            if future_hc is not None:
                try:
                    hc_found = future_hc.result()
                except ReadingError as error:
                    hc_error = error
            try:
                bo_found = future_bo.result()
            except ReadingError as error:
                bo_error = error
        if hc_found:
            try:
                hc_book = _hc_book_by_id(ctx, hc_found[0]["hardcover_id"], timeout=timeout)
            except ReadingError as error:
                hc_error = error
        if hc_book is not None:
            bo_book = next((c for c in bo_found if c.get("hardcover_id") == hc_book.get("hardcover_id")), None)
            if bo_book is None:
                bo_book = next((c for c in bo_found if _same_title(c.get("title"), hc_book["title"])), None)
        elif bo_found:
            bo_book = bo_found[0]

    if hc_book is None and bo_book is None:
        if hc_error is not None and bo_error is not None:
            raise ReadingError(f"No pude buscar el libro: {bo_error}; y {hc_error}")
        if not _has_hc(ctx) and bo_error is not None:
            raise bo_error
        if hc_error is not None and not _has_hc(ctx):
            raise hc_error
        raise NotFound("No encontré ese libro en Hardcover ni en BookOrbit")

    if bo_book is not None and bo_book.get("bookorbit_id") is not None:
        if not bo_book.get("bookorbit_url"):
            bo_book["bookorbit_url"] = _bo_url(ctx, bo_book["bookorbit_id"])
    if hc_book is not None and hc_book.get("hardcover_id") is not None:
        hc_book["hardcover_url"] = hc_book.get("hardcover_url") or _hc_url(hc_book)

    base = hc_book or bo_book or {}
    other = bo_book if base is hc_book else hc_book
    if base is hc_book and bo_book:
        for key in ("bookorbit_id", "bookorbit_url", "bookorbit_state"):
            if bo_book.get(key) is not None:
                base[key] = bo_book[key]
        if not base.get("subtitle") and bo_book.get("subtitle"):
            base["subtitle"] = bo_book["subtitle"]
    elif base is bo_book and hc_book:
        base["hardcover_id"] = hc_book.get("hardcover_id")
        base["hardcover_url"] = hc_book.get("hardcover_url")
        base["hardcover_state"] = hc_book.get("hardcover_state")
        base["slug"] = hc_book.get("slug")
        for key in ("subtitle", "description", "rating", "ratings_count", "users_count", "year", "pages", "cover_url"):
            if base.get(key) in (None, "", []) and hc_book.get(key) not in (None, "", []):
                base[key] = hc_book[key]
        if not base.get("authors") and hc_book.get("authors"):
            base["authors"] = hc_book["authors"]
    if base is hc_book and bo_book and not base.get("bookorbit_state"):
        base["bookorbit_state"] = bo_book.get("bookorbit_state")
    if hc_book is not None:
        base["hardcover_id"] = hc_book.get("hardcover_id")
        base["hardcover_url"] = hc_book.get("hardcover_url")
        base["hardcover_state"] = hc_book.get("hardcover_state")
        base["slug"] = hc_book.get("slug")
    else:
        base.setdefault("hardcover_state", None)
    base.setdefault("bookorbit_state", None)
    base.setdefault("hardcover_id", None)
    base.setdefault("bookorbit_id", None)
    base.setdefault("authors", [])
    base.setdefault("title", "Sin título")
    base.pop("source", None)
    _merge_states(base, base.get("bookorbit_state"), base.get("hardcover_state"))
    return base


def _item_from_hc_row(row):
    item = _hc_row_to_item(row)
    return item


def _progress_item(info, ctx=None):
    state_bo = info.get("bookorbit_state") or {}
    state_hc = info.get("hardcover_state") or {}
    progress = info.get("progress_percent")
    source = info.get("progress_source")
    if progress is None:
        bo_progress = state_bo.get("progress_percent")
        hc_progress = state_hc.get("progress_percent")
        if bo_progress is not None and (bo_progress > 0 or hc_progress is None):
            progress, source = bo_progress, "bookorbit"
        elif hc_progress is not None:
            progress, source = hc_progress, "hardcover"
    bookorbit_url = info.get("bookorbit_url")
    if not bookorbit_url and ctx is not None and info.get("bookorbit_id") is not None:
        bookorbit_url = _bo_url(ctx, info["bookorbit_id"])
    hardcover_url = info.get("hardcover_url")
    if not hardcover_url and info.get("hardcover_id") is not None:
        hardcover_url = _hc_url({"id": info["hardcover_id"], "slug": info.get("slug")})
    return {
        "title": info.get("title") or "Sin título",
        "authors": info.get("authors") or [],
        "bookorbit_id": info.get("bookorbit_id"),
        "hardcover_id": info.get("hardcover_id"),
        "progress_percent": progress,
        "progress_source": source,
        "status": state_bo.get("status_label") or state_hc.get("status"),
        "started_at": state_bo.get("started_at") or state_hc.get("started_at"),
        "finished_at": state_bo.get("finished_at") or state_hc.get("finished_at"),
        "updated_at": state_bo.get("updated_at") or state_hc.get("last_read_date"),
        "last_read_at": state_bo.get("last_read_at") or state_hc.get("last_read_date"),
        "cover_url": info.get("cover_url"),
        "bookorbit_url": bookorbit_url,
        "hardcover_url": hardcover_url,
    }


def _merge_progress(bo_items, hc_items, ctx=None):
    merged = {}
    order = []
    for item in bo_items:
        key = ("hc", item.get("hardcover_id")) if item.get("hardcover_id") else ("title", _clean(item.get("title")).casefold())
        entry = _progress_item(item, ctx)
        merged[key] = entry
        order.append(key)
    for item in hc_items:
        key = ("hc", item.get("hardcover_id")) if item.get("hardcover_id") else ("title", _clean(item.get("title")).casefold())
        entry = _progress_item(item, ctx)
        if key in merged:
            current = merged[key]
            if current.get("progress_percent") in (None, 0) and entry.get("progress_percent") is not None:
                current["progress_percent"] = entry["progress_percent"]
                current["progress_source"] = entry["progress_source"]
            for field in ("hardcover_id", "hardcover_url", "started_at", "finished_at", "status", "last_read_at", "cover_url"):
                if not current.get(field) and entry.get(field):
                    current[field] = entry[field]
        else:
            merged[key] = entry
            order.append(key)
    return [merged[key] for key in order]


# --- tools ---


def _bo_account(ctx, timeout=TIMEOUT):
    """Who BookOrbit says the key is (one call, ``/auth/me``): the name, or None when it gives
    none. Raises as ``bo_request`` does: KeyRefused, Unreachable, NotFound (not BookOrbit)."""
    me = bo_request(ctx, "GET", "/auth/me", timeout=timeout)
    if not isinstance(me, dict):
        raise Unreachable("BookOrbit respondió con algo inesperado")
    user = me.get("user") if isinstance(me.get("user"), dict) else me
    name = user.get("username") or user.get("displayName") or user.get("name") or user.get("email")
    return _clean(name) or None


def _hc_account(ctx, timeout=TIMEOUT):
    """Who Hardcover says the token is (one call): the username, or None. Raises as ``hc_query``."""
    return _clean(_hc_me(hc_query(ctx, "{ me { id username } }", timeout=timeout)).get("username")) or None


def tool_status(ctx, payload):
    bookorbit = {"connected": False, "account": None, "error": None}
    hardcover = {"connected": False, "account": None, "error": None}
    try:
        bookorbit = {"connected": True, "account": _bo_account(ctx), "error": None}
    except ReadingError as error:
        bookorbit["error"] = str(error)
    if _has_hc(ctx):
        try:
            hardcover = {"connected": True, "account": _hc_account(ctx), "error": None}
        except ReadingError as error:
            hardcover["error"] = str(error)
    else:
        hardcover["error"] = "Falta el token de API de Hardcover en los ajustes del plugin"
    parts = []
    parts.append("BookOrbit responde" if bookorbit["connected"] else "BookOrbit no responde")
    parts.append("Hardcover responde" if hardcover["connected"] else "Hardcover está pendiente o no responde")
    return {"done": "; ".join(parts), "bookorbit": bookorbit, "hardcover": hardcover}


def tool_search(ctx, payload):
    query = _clean(payload.get("query"))
    limit = max(1, min(20, int(payload.get("limit") or 8)))
    if not query:
        raise ReadingError("Indica qué libro buscar")
    found = []
    hc_error = None
    bo_error = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        future_hc = pool.submit(lambda: _hc_search(ctx, query, limit=limit)) if _has_hc(ctx) else None
        future_bo = pool.submit(lambda: _bo_search_books(ctx, query, limit=limit))
        hc_rows = []
        if future_hc is not None:
            try:
                hc_rows = future_hc.result()
            except ReadingError as error:
                hc_error = error
        try:
            bo_rows = future_bo.result()
        except ReadingError as error:
            bo_rows = []
            bo_error = error
    if future_hc is None:
        hc_error = "sin token de Hardcover"
    by_hc = {str(c.get("hardcover_id")): c for c in bo_rows if c.get("hardcover_id")}
    seen = set()
    for row in hc_rows:
        bo = by_hc.get(str(row.get("hardcover_id")))
        item = {
            "hardcover_id": row.get("hardcover_id"),
            "bookorbit_id": bo.get("bookorbit_id") if bo else None,
            "title": row.get("title"),
            "authors": row.get("authors") or [],
            "year": row.get("year"),
            "in_bookorbit": bo is not None,
            "in_hardcover": True,
            "hardcover_url": row.get("hardcover_url"),
            "bookorbit_url": bo.get("bookorbit_url") if bo else None,
            "rating": row.get("rating"),
        }
        found.append(item)
        seen.add(("hc", row.get("hardcover_id")))
    for row in bo_rows:
        if row.get("hardcover_id") and ("hc", row["hardcover_id"]) in seen:
            continue
        item = {
            "hardcover_id": row.get("hardcover_id"),
            "bookorbit_id": row.get("bookorbit_id"),
            "title": row.get("title"),
            "authors": row.get("authors") or [],
            "year": row.get("year"),
            "in_bookorbit": True,
            "in_hardcover": False,
            "hardcover_url": None,
            "bookorbit_url": row.get("bookorbit_url") if row.get("bookorbit_id") else None,
            "rating": row.get("rating"),
        }
        found.append(item)
        if len(found) >= limit:
            break
    found = found[:limit]
    if not found:
        detail = f" ({hc_error})" if hc_error and not bo_rows else ""
        return {"done": f"No encontré «{query}» en Hardcover ni en BookOrbit{detail}", "results": []}
    count = "un libro" if len(found) == 1 else f"{len(found)} libros"
    return {"done": f"Encontré {count} para «{query}»", "results": found}


def tool_book(ctx, payload):
    info = book_info(
        ctx,
        title=payload.get("title"),
        hardcover_id=payload.get("hardcover_id"),
        bookorbit_id=payload.get("bookorbit_id"),
    )
    state_bo = info.get("bookorbit_state") or {}
    state_hc = info.get("hardcover_state") or {}
    bits = []
    if info.get("progress_percent") is not None:
        bits.append(f"al {info['progress_percent']:g} %")
    if state_bo.get("status_label"):
        bits.append(state_bo["status_label"].lower())
    elif state_hc.get("status"):
        bits.append(state_hc["status"].lower())
    place = " en BookOrbit y Hardcover" if info.get("bookorbit_id") and info.get("hardcover_id") else (
        " en BookOrbit" if info.get("bookorbit_id") else " en Hardcover"
    )
    detail = ("; " + " · ".join(bits)) if bits else ""
    authors = _join(info.get("authors") or [], ", ")
    said = f"«{info['title']}»" + (f", de {authors}" if authors else "") + place + detail
    return {"done": said, "book": info}


def tool_progress(ctx, payload):
    limit = max(1, min(15, int(payload.get("limit") or 5)))
    source = payload.get("source") or "all"
    bo_items, hc_items = [], []
    bo_error = hc_error = None

    def load_bo():
        return _bo_current_reading(ctx, limit=limit)

    def load_hc():
        if not _has_hc(ctx) or source == "bookorbit":
            return []
        return _hc_current_reading(ctx, limit=limit)

    with ThreadPoolExecutor(max_workers=2) as pool:
        future_bo = pool.submit(load_bo) if source in ("all", "bookorbit") else None
        future_hc = pool.submit(load_hc) if source in ("all", "hardcover") else None
        if future_bo is not None:
            try:
                bo_items = future_bo.result()
            except ReadingError as error:
                bo_error = error
        if future_hc is not None:
            try:
                hc_items = future_hc.result()
            except ReadingError as error:
                hc_error = error
    if source == "bookorbit" and bo_error is not None:
        raise bo_error
    if source == "hardcover" and (not _has_hc(ctx) or hc_error is not None):
        raise hc_error if hc_error is not None else MissingConfig("Falta el token de API de Hardcover en los ajustes del plugin")
    if source == "all" and bo_items == [] and hc_items == [] and bo_error is not None:
        raise bo_error
    items = _merge_progress(bo_items, hc_items, ctx)[:limit]
    if not items:
        return {"done": "No tienes libros en lectura ahora mismo", "books": []}
    count = "un libro" if len(items) == 1 else f"{len(items)} libros"
    return {"done": f"Tienes {count} en lectura", "books": items}


def _bookorbit_annotation_item(row, book_title=None, author=None):
    return {
        "source": "bookorbit",
        "kind": "highlight",
        "book": _clean(row.get("bookTitle")) or book_title or None,
        "author": _clean(row.get("author")) or author or None,
        "book_id": _as_int(row.get("bookId")),
        "text": _clean(row.get("text")),
        "note": _clean(row.get("note")) or None,
        "chapter": _clean(row.get("chapterTitle")) or None,
        "at": row.get("highlightedAt") or row.get("createdAt"),
        "color": row.get("color"),
        "style": row.get("style"),
    }


def tool_notes(ctx, payload):
    limit = max(1, min(50, int(payload.get("limit") or 20)))
    kind = payload.get("kind") or "all"
    query = _clean(payload.get("query"))
    book_id = _as_int(payload.get("book_id"))
    hardcover_id = _as_int(payload.get("hardcover_id"))
    notes = []
    context = None

    if book_id is not None or hardcover_id is not None:
        if book_id is None and hardcover_id is not None:
            info = book_info(ctx, hardcover_id=hardcover_id)
            book_id = info.get("bookorbit_id")
            if book_id is None:
                hc_book = _hc_book_by_id(ctx, hardcover_id)
                book_title = hc_book["title"]
            else:
                context = book_id
        detail_hc_id = None
        if book_id is not None:
            detail = _bo_book(ctx, book_id)
            detail_hc_id = detail.get("hardcover_id")
            book_title = detail["title"]
            author = _join(detail.get("authors") or [], ", ") or None
            context = book_id
            source_errors = []
            tried = 0
            if kind in ("all", "highlight"):
                tried += 1
                try:
                    for row in _bo_annotations(ctx, book_id=book_id, limit=200):
                        notes.append(_bookorbit_annotation_item(row, book_title, author))
                except ReadingError as error:
                    source_errors.append(error)
            if kind in ("all", "bookmark"):
                tried += 1
                try:
                    for row in _bo_bookmarks(ctx, book_id):
                        notes.append(
                            {
                                "source": "bookorbit",
                                "kind": "bookmark",
                                "book": book_title,
                                "author": author,
                                "book_id": book_id,
                                "text": _clean(row.get("title")) or "Marcador",
                                "note": _clean(row.get("note")) or None,
                                "chapter": _clean(row.get("chapterId")) or None,
                                "at": row.get("createdAt"),
                            }
                        )
                except ReadingError as error:
                    source_errors.append(error)
            if kind in ("all", "journal"):
                tried += 1
                try:
                    for row in _bo_journal(ctx, book_id):
                        notes.append(
                            {
                                "source": "bookorbit",
                                "kind": "journal",
                                "book": book_title,
                                "author": author,
                                "book_id": book_id,
                                "text": _clean(row.get("body")),
                                "quote": _clean(row.get("quote")) or None,
                                "note": None,
                                "chapter": _clean(row.get("chapterTitle")) or None,
                                "at": row.get("createdAt"),
                            }
                        )
                except ReadingError as error:
                    source_errors.append(error)
            if source_errors and len(source_errors) == tried:
                raise source_errors[0]
            state = detail.get("bookorbit_state") or {}
            if kind in ("all", "review") and state.get("personal_note"):
                notes.append(
                    {
                        "source": "bookorbit",
                        "kind": "review",
                        "book": book_title,
                        "author": author,
                        "book_id": book_id,
                        "text": state["personal_note"],
                        "note": None,
                        "at": None,
                    }
                )
        if hardcover_id is None and book_id is not None and _has_hc(ctx):
            hardcover_id = detail_hc_id
            if hardcover_id is None:
                try:
                    info = book_info(ctx, bookorbit_id=book_id)
                    hardcover_id = info.get("hardcover_id")
                except ReadingError:
                    hardcover_id = None
        if hardcover_id is not None and kind in ("all", "journal", "review", "note"):
            try:
                hc_book = _hc_book_by_id(ctx, hardcover_id)
                state = hc_book.get("hardcover_state") or {}
                title = hc_book.get("title") or book_title
                author = _join(hc_book.get("authors") or [], ", ") or None
                if kind in ("all", "review") and state.get("review"):
                    notes.append(
                        {
                            "source": "hardcover",
                            "kind": "review",
                            "book": title,
                            "author": author,
                            "hardcover_id": hardcover_id,
                            "text": state["review"],
                            "note": None,
                            "at": state.get("finished_at"),
                        }
                    )
                if kind in ("all", "note") and state.get("private_notes"):
                    notes.append(
                        {
                            "source": "hardcover",
                            "kind": "note",
                            "book": title,
                            "author": author,
                            "hardcover_id": hardcover_id,
                            "text": state["private_notes"],
                            "note": None,
                            "at": None,
                        }
                    )
                if kind in ("all", "journal"):
                    for entry in state.get("journals") or []:
                        notes.append(
                            {
                                "source": "hardcover",
                                "kind": "journal",
                                "book": title,
                                "author": author,
                                "hardcover_id": hardcover_id,
                                "text": entry.get("text"),
                                "note": entry.get("event"),
                                "at": entry.get("at"),
                            }
                        )
            except ReadingError:
                if not notes:
                    raise
    else:
        if kind not in ("all", "highlight"):
            return {
                "done": "Para ver marcadores, diario o reseñas en BookOrbit indícame un libro; sin libro solo puedo buscar subrayados y notas",
                "notes": [],
            }
        rows = _bo_annotations(ctx, query=query or None, limit=max(limit, 50))
        for row in rows:
            notes.append(_bookorbit_annotation_item(row))

    notes = [note for note in notes if note.get("text") or note.get("note")]
    notes.sort(key=lambda note: str(note.get("at") or ""), reverse=True)
    notes = notes[:limit]
    if not notes:
        said = "No encontré notas ni subrayados" + (f" para «{query}»" if query else "")
        return {"done": said, "notes": []}
    count = "una nota o subrayado" if len(notes) == 1 else f"{len(notes)} notas y subrayados"
    return {"done": f"Encontré {count}", "notes": notes}


def tool_words(ctx, payload):
    limit = max(1, min(100, int(payload.get("limit") or 30)))
    query = _clean(payload.get("query"))
    book_id = _as_int(payload.get("book_id"))
    rows = _bo_annotations(ctx, book_id=book_id, query=query or None, limit=max(limit * 4, 100))
    words = []
    seen = set()
    for row in rows:
        text = _clean(row.get("text"))
        if not text:
            continue
        length = len(text)
        parts = [p for p in re.split(r"\s+", text) if p]
        if length > 80 or len(parts) > 6:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        words.append(
            {
                "word": text,
                "note": _clean(row.get("note")) or None,
                "book": _clean(row.get("bookTitle")) or None,
                "author": _clean(row.get("author")) or None,
                "book_id": _as_int(row.get("bookId")),
                "chapter": _clean(row.get("chapterTitle")) or None,
                "at": row.get("highlightedAt") or row.get("createdAt"),
                "color": row.get("color"),
            }
        )
        if len(words) >= limit:
            break
    if not words:
        return {
            "done": "No encontré subrayados cortos que parezcan palabras o expresiones; BookOrbit no separa un vocabulario propio de los subrayados",
            "words": [],
        }
    count = "una palabra o expresión corta" if len(words) == 1 else f"{len(words)} palabras o expresiones cortas"
    return {"done": f"Encontré {count} en tus subrayados", "words": words}


def _hc_lists(ctx, timeout=TIMEOUT):
    """The owner's Hardcover lists, the last changed first."""
    rows = _hc_me(hc_query(ctx, LISTS_HC, timeout=timeout)).get("lists") or []
    return [
        {
            "id": _as_int(row.get("id")),
            "name": _clean(row.get("name")),
            "description": _clean(row.get("description")) or None,
            "books_count": _as_int(row.get("books_count")) or 0,
            "ranked": bool(row.get("ranked")),
            "public": bool(row.get("public")),
            "slug": _clean(row.get("slug")) or None,
            "url": f"https://hardcover.app/lists/{row.get('slug')}" if row.get("slug") else None,
        }
        for row in rows
        if isinstance(row, dict)
    ]


def tool_lists(ctx, payload):
    lists = _hc_lists(ctx)
    if not lists:
        return {"done": "No tienes listas en Hardcover", "lists": []}
    count = "una lista" if len(lists) == 1 else f"{len(lists)} listas"
    return {"done": f"Tienes {count} en Hardcover", "lists": lists}


def _is_want_to_read_shelf(list_name):
    return _clean(list_name).casefold() in SHELF_LIST_ALIASES


def tool_add_to_list(ctx, payload):
    book_id = _as_int(payload.get("hardcover_id"))
    if book_id is None:
        raise ReadingError("Indica el id de Hardcover del libro")
    list_name = _clean(payload.get("list")) or _clean(ctx.config.get("default_list")) or DEFAULT_LIST
    return add_to_list(ctx, book_id, list_name, bool(payload.get("create", True)), allow_on_ask=False)


def add_to_list(ctx, book_id, list_name, create=True, allow_on_ask=False):
    verdict = ctx.gate(WRITE_CLASS).verdict
    if verdict == "deny" or (verdict == "ask" and not allow_on_ask):
        return {"done": "No añadí el libro: la escritura en Hardcover está apagada o pide permiso en Autonomía", "added": False}
    data = hc_query(ctx, LISTS_HC)
    me = _hc_me(data)
    rows = [row for row in (me.get("lists") or []) if isinstance(row, dict)]
    target = None
    if list_name.isdigit():
        target = next((row for row in rows if _as_int(row.get("id")) == int(list_name)), None)
    if target is None:
        target = next((row for row in rows if _clean(row.get("name")).casefold() == list_name.casefold()), None)
    if target is None and list_name.isdigit() and not _is_want_to_read_shelf(list_name):
        # an id chosen on the settings page whose list is gone: never a new list named by a number
        return {"done": "Esa lista ya no está en Hardcover: elige otra en los ajustes del plugin", "added": False, "list_found": False}
    if target is None and _is_want_to_read_shelf(list_name):
        existing = _find_user_book(ctx, book_id)
        if existing and _status_id(existing.get("status_id")) == "want_to_read":
            return {
                "done": "El libro ya estaba en «Quiero leer» (Want to Read) en Hardcover",
                "added": False,
                "already": True,
                "shelf": True,
                "list_id": None,
                "list_name": "Quiero leer",
                "book_id": book_id,
            }
        result = tool_set_status(ctx, {"hardcover_id": book_id, "status": "want_to_read"})
        return {
            "done": "Puse el libro en «Quiero leer» (Want to Read) en Hardcover: en Hardcover esa no es una lista propia, es el estante de estado",
            "added": True,
            "shelf": True,
            "list_id": None,
            "list_name": result.get("status") or "Quiero leer",
            "book_id": book_id,
        }
    if target is None:
        if not create:
            return {"done": f"No tienes ninguna lista llamada «{list_name}» en Hardcover", "added": False, "list_found": False}
        answer = hc_query(ctx, INSERT_LIST_HC, {"object": {"name": list_name}})
        result = answer.get("insert_list") or {}
        errors = result.get("errors") or []
        list_id = _as_int(result.get("id"))
        if errors or list_id is None:
            detail = _clean(errors[0]) if errors else "sin id"
            raise ReadingError(f"Hardcover no creó la lista «{list_name}»: {detail}")
        target = {"id": list_id, "name": list_name}
        created = True
    else:
        created = False
    list_id = _as_int(target.get("id"))
    name = _clean(target.get("name")) or list_name
    check = hc_query(ctx, LIST_ONE_HC, {"id": list_id, "book_id": book_id})
    detail = check.get("lists_by_pk") if isinstance(check.get("lists_by_pk"), dict) else {}
    existing = [row for row in (detail.get("list_books") or []) if isinstance(row, dict)]
    if existing:
        book = _first((existing[0].get("book") if isinstance(existing[0], dict) else None)) or {}
        title = _clean(book.get("title")) or f"el libro {book_id}"
        return {
            "done": f"«{title}» ya estaba en la lista «{name}» de Hardcover",
            "added": False,
            "already": True,
            "list_id": list_id,
            "list_name": name,
            "book_id": book_id,
        }
    answer = hc_query(ctx, INSERT_LIST_BOOK_HC, {"object": {"list_id": list_id, "book_id": book_id}})
    result = answer.get("insert_list_book") or {}
    if _as_int(result.get("id")) is None:
        raise ReadingError(f"Hardcover no añadió el libro a la lista «{name}»")
    book = _first((result.get("list_book") or {}).get("book")) or {}
    title = _clean(book.get("title")) or f"el libro {book_id}"
    said = f"Añadí «{title}» a la lista «{name}» en Hardcover" + (" (lista nueva)" if created else "")
    return {
        "done": said,
        "added": True,
        "created_list": created,
        "list_id": list_id,
        "list_name": name,
        "book_id": book_id,
    }


def _find_user_book(ctx, book_id):
    data = hc_query(ctx, FIND_USER_BOOK_HC, {"book_id": book_id})
    rows = _hc_me(data).get("user_books") or []
    return rows[0] if rows and isinstance(rows[0], dict) else None


def _status_id(value):
    raw = _clean(value).casefold()
    alias = STATUS_ALIASES.get(raw, raw)
    if alias in STATUS_IDS:
        return STATUS_IDS[alias]
    if raw.isdigit() and int(raw) in STATUS_NAMES:
        return int(raw)
    return None


def tool_set_status(ctx, payload):
    book_id = _as_int(payload.get("hardcover_id"))
    status_id = _status_id(payload.get("status"))
    if book_id is None or status_id is None:
        raise ReadingError("Indica el libro y un estado válido (want_to_read, reading, read, paused, dnf o ignored)")
    updates = {"status_id": status_id}
    rating = payload.get("rating")
    if rating is not None:
        rating = _as_float(rating)
        if rating is None or not (0.5 <= rating <= 5.0) or abs(rating * 2 - round(rating * 2)) > 1e-9:
            raise ReadingError("La nota debe ir de 0,5 a 5 en pasos de 0,5")
        updates["rating"] = rating
    if "notes" in payload and payload.get("notes") is not None:
        updates["private_notes"] = _clean(payload.get("notes"))
    existing = _find_user_book(ctx, book_id)
    if existing:
        answer = hc_query(ctx, UPDATE_USER_BOOK_HC, {"id": existing["id"], "object": updates})
        result = answer.get("update_user_book") or {}
        if result.get("error"):
            raise ReadingError(f"Hardcover no actualizó el libro: {_clean(result['error'])}")
    else:
        object_ = {"book_id": book_id, **updates}
        answer = hc_query(ctx, INSERT_USER_BOOK_HC, {"object": object_})
        result = answer.get("insert_user_book") or {}
        if result.get("error"):
            raise ReadingError(f"Hardcover no añadió el libro: {_clean(result['error'])}")
    _refresh_home_quietly(ctx)
    return {
        "done": f"Puse el libro en «{STATUS_NAMES[status_id]}» en Hardcover",
        "changed": True,
        "hardcover_id": book_id,
        "status": STATUS_NAMES[status_id],
    }


def tool_update_progress(ctx, payload):
    book_id = _as_int(payload.get("hardcover_id"))
    if book_id is None:
        raise ReadingError("Indica el id de Hardcover del libro")
    percent = payload.get("percent")
    pages = _as_int(payload.get("pages"))
    if percent is None and pages is None:
        raise ReadingError("Indica el porcentaje leído o la página por la que vas")
    fraction = None
    if percent is not None:
        percent = _as_float(percent)
        if percent is None or not (0 <= percent <= 100):
            raise ReadingError("El porcentaje debe estar entre 0 y 100")
        fraction = round(percent / 100.0, 4)
    if pages is not None and pages < 0:
        raise ReadingError("La página no puede ser negativa")
    if fraction is None and pages is not None:
        hc_book = _hc_book_by_id(ctx, book_id)
        total = hc_book.get("pages")
        if not total or total <= 0:
            raise ReadingError("Hardcover no tiene el total de páginas de este libro; dime el porcentaje leído")
        fraction = round(max(0.0, min(1.0, pages / float(total))), 4)
        percent = round(fraction * 100.0, 1)
    existing = _find_user_book(ctx, book_id)
    if existing:
        user_book_id = existing["id"]
        if _status_id(existing.get("status_id")) in (None, "want_to_read", "ignored"):
            hc_query(ctx, UPDATE_USER_BOOK_HC, {"id": user_book_id, "object": {"status_id": 2}})
    else:
        answer = hc_query(ctx, INSERT_USER_BOOK_HC, {"object": {"book_id": book_id, "status_id": 2}})
        result = answer.get("insert_user_book") or {}
        if result.get("error") or _as_int(result.get("id")) is None:
            raise ReadingError("Hardcover no añadió el libro para guardar el progreso")
        user_book_id = result["id"]
        existing = {"id": user_book_id, "user_book_reads": []}
    reads = existing.get("user_book_reads") or []
    latest = reads[0] if reads and isinstance(reads[0], dict) else None
    dates = {"progress": fraction}
    if pages is not None:
        dates["progress_pages"] = pages
    if latest and _as_int(latest.get("id")) is not None:
        answer = hc_query(ctx, UPDATE_READ_HC, {"id": latest["id"], "object": dates})
        result = answer.get("update_user_book_read") or {}
    else:
        dates["started_at"] = date.today().isoformat()
        answer = hc_query(ctx, INSERT_READ_HC, {"user_book_id": user_book_id, "user_book_read": dates})
        result = answer.get("insert_user_book_read") or {}
    if result.get("error"):
        raise ReadingError(f"Hardcover no guardó el progreso: {_clean(result['error'])}")
    _refresh_home_quietly(ctx)
    page_part = f" (página {pages})" if pages is not None else ""
    return {
        "done": f"Guardé el progreso en Hardcover: {percent:g} %{page_part}",
        "changed": True,
        "hardcover_id": book_id,
        "progress_percent": percent,
    }


def tool_log_journal(ctx, payload):
    book_id = _as_int(payload.get("hardcover_id"))
    entry = _clean(payload.get("entry"))
    if book_id is None or not entry:
        raise ReadingError("Indica el libro y el texto de la nota")
    event = _clean(payload.get("event")) or "note"
    object_ = {
        "book_id": book_id,
        "event": event,
        "entry": entry[:5000],
        "privacy_setting_id": 1,
        "tags": [],
    }
    day = _clean(payload.get("date"))
    if day:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ReadingError("La fecha debe ser AAAA-MM-DD")
        object_["action_at"] = day
    answer = hc_query(ctx, INSERT_JOURNAL_HC, {"object": object_})
    result = answer.get("insert_reading_journal") or {}
    errors = result.get("errors") or []
    if errors or _as_int(result.get("id")) is None:
        detail = _clean(errors[0]) if errors else "sin id"
        raise ReadingError(f"Hardcover no guardó la nota: {detail}")
    return {"done": "Guardé la nota en el diario de lectura de Hardcover", "changed": True, "journal_id": result.get("id")}


# --- mentions, writing action and cards ---


def mentions(ctx, payload):
    """Up to five books for the words typed; with no words (opened in the bar), the ones being
    read, from Hardcover's Leyendo and BookOrbit's reading, drawn the same way."""
    query = _clean(payload.get("q"))[:200]
    if query:
        if len(query) < 2:
            return {"entries": []}

        def load_hc():
            if not _has_hc(ctx):
                return []
            return _hc_search(ctx, query, limit=5, timeout=MENTION_TIMEOUT)

        def load_bo():
            return _bo_query_books(ctx, q=query, limit=5, timeout=MENTION_TIMEOUT)
    else:

        def load_hc():
            if not _has_hc(ctx):
                return []
            return _hc_current_reading(ctx, limit=5, timeout=MENTION_TIMEOUT)

        def load_bo():
            hidden = _hidden_terms(ctx)
            rows = _bo_reading(ctx, 5 + len(hidden), timeout=MENTION_TIMEOUT)
            return [row for row in rows if not _is_hidden_item(row, hidden)][:5]

    hc_rows, bo_rows = [], []

    with ThreadPoolExecutor(max_workers=2) as pool:
        future_hc = pool.submit(load_hc)
        future_bo = pool.submit(load_bo)
        try:
            hc_rows = future_hc.result(timeout=MENTION_TIMEOUT + 0.3)
        except Exception:
            hc_rows = []
        try:
            bo_rows = future_bo.result(timeout=MENTION_TIMEOUT + 0.3)
        except Exception:
            bo_rows = []

    by_hc = {str(row["hardcover_id"]): row for row in bo_rows if row.get("hardcover_id")}
    list_name = _clean(ctx.config.get("default_list")) or DEFAULT_LIST
    shelf_target = _is_want_to_read_shelf(list_name)
    entry_detail = (
        "Se marca como «Quiero leer»"
        if shelf_target
        else "En tu lista de Hardcover"
        if list_name.isdigit()  # a list chosen on the settings page is saved by its id
        else f"En «{_trim(list_name, 12)}» de Hardcover"
    )
    entry_says = (
        "y lo marca como «Quiero leer»"
        if shelf_target
        else "y lo añade a tu lista de Hardcover"
    )
    entries = []
    seen = set()
    for row in hc_rows:
        hc_id = row.get("hardcover_id")
        if hc_id is None or ("hc", hc_id) in seen:
            continue
        seen.add(("hc", hc_id))
        bo = by_hc.get(str(hc_id))
        details = [a for a in row.get("authors") or [] if a][:2]
        if row.get("year"):
            details.append(str(row["year"]))
        if bo:
            details.append("en tu BookOrbit")
        details.append("Hardcover")
        ident = f"hc:{hc_id}"
        entry = {
            "id": ident,
            "title": row["title"],
            "subtitle": _join(details),
            "place": {"label": "Insertar ficha", "view": "book", "params": {"id": ident}},
            "actions": [
                {
                    "action": "add-to-list",
                    "label": "Añadir a lista",
                    "detail": entry_detail,
                    "icon": "bookmark",
                    "says": entry_says,
                    "input": {"hardcover_id": hc_id, "list": list_name},
                }
            ],
        }
        entries.append(entry)
        if len(entries) >= 5:
            break
    for row in bo_rows:
        hc_id = row.get("hardcover_id")
        if hc_id is not None and ("hc", hc_id) in seen:
            continue
        bo_id = row.get("bookorbit_id")
        if bo_id is None:
            continue
        ident = f"bo:{bo_id}"
        if ("bo", bo_id) in seen:
            continue
        seen.add(("bo", bo_id))
        details = [a for a in row.get("authors") or [] if a][:2]
        if row.get("year"):
            details.append(str(row["year"]))
        details.append("en tu BookOrbit")
        entry = {
            "id": ident,
            "title": row["title"],
            "subtitle": _join(details),
            "place": {"label": "Insertar ficha", "view": "book", "params": {"id": ident}},
        }
        if hc_id is not None:
            entry["actions"] = [
                {
                    "action": "add-to-list",
                    "label": "Añadir a lista",
                    "detail": entry_detail,
                    "icon": "bookmark",
                    "says": entry_says,
                    "input": {"hardcover_id": hc_id, "list": list_name},
                }
            ]
        entries.append(entry)
        if len(entries) >= 5:
            break
    return {"entries": entries}


def writing_add_to_list(ctx, payload):
    passed = payload.get("input") if isinstance(payload.get("input"), dict) else {}
    book_id = _as_int(passed.get("hardcover_id"))
    list_name = _clean(passed.get("list")) or _clean(ctx.config.get("default_list")) or DEFAULT_LIST
    if book_id is None:
        return {"done": "No añadí el libro: falta el id de Hardcover"}
    try:
        return add_to_list(ctx, book_id, list_name, create=True, allow_on_ask=True)
    except ReadingError as error:
        return {"done": f"No añadí el libro: {error}", "added": False}


def _card_shell(children, comps):
    return [{"id": "root", "component": "Column", "children": children, "gap": "small"}, *comps]


def _text(cid, text, variant=None, tone=None):
    comp = {"id": cid, "component": "Text", "text": text}
    if variant:
        comp["variant"] = variant
    if tone:
        comp["tone"] = tone
    return comp


def _book_card_notes(ctx, info):
    """Read a book's BookOrbit annotations, bookmarks and journal for its card."""
    book_id = info.get("bookorbit_id")
    rows = []
    counts = {"annotations": 0, "noted": 0, "bookmarks": 0, "journal": 0}
    state_bo = info.get("bookorbit_state") or {}
    personal_note = _clean(state_bo.get("personal_note"))
    if personal_note:
        rows.append(
            {
                "kind": "Reseña",
                "text": personal_note,
                "note": None,
                "chapter": None,
                "at": None,
            }
        )
    if not book_id:
        return {"counts": counts, "rows": rows} if rows else None

    def load_annotations():
        return _bo_annotations(ctx, book_id=book_id, limit=200)

    def load_bookmarks():
        return _bo_bookmarks(ctx, book_id)

    def load_journal():
        return _bo_journal(ctx, book_id)

    annotations, bookmarks, journal = [], [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            ("annotations", pool.submit(load_annotations)),
            ("bookmarks", pool.submit(load_bookmarks)),
            ("journal", pool.submit(load_journal)),
        ]
        for name, future in futures:
            try:
                value = future.result()
            except Exception:
                continue
            if name == "annotations":
                annotations = value
            elif name == "bookmarks":
                bookmarks = value
            else:
                journal = value

    for row in annotations:
        text = _clean(row.get("text"))
        note = _clean(row.get("note"))
        if not text and not note:
            continue
        counts["annotations"] += 1
        if note:
            counts["noted"] += 1
        rows.append(
            {
                "kind": "Subrayado" if text else "Nota",
                "text": text or note,
                "note": note if text else None,
                "chapter": _clean(row.get("chapterTitle")) or None,
                "at": row.get("highlightedAt") or row.get("createdAt"),
            }
        )
    for row in bookmarks:
        counts["bookmarks"] += 1
        rows.append(
            {
                "kind": "Marcador",
                "text": _clean(row.get("title")) or "Marcador",
                "note": _clean(row.get("note")) or None,
                "chapter": _clean(row.get("chapterId")) or None,
                "at": row.get("createdAt"),
            }
        )
    for row in journal:
        body = _clean(row.get("body"))
        quote = _clean(row.get("quote"))
        if not body and not quote:
            continue
        counts["journal"] += 1
        rows.append(
            {
                "kind": "Diario",
                "text": body or quote,
                "note": quote if body and quote else None,
                "chapter": _clean(row.get("chapterTitle")) or None,
                "at": row.get("createdAt"),
            }
        )
    rows.sort(key=lambda row: str(row.get("at") or ""), reverse=True)
    if not rows and not any(counts.values()):
        return None
    return {"counts": counts, "rows": rows}


def _notes_summary(counts):
    bits = []
    if counts.get("annotations"):
        count = counts["annotations"]
        label = "una anotación" if count == 1 else f"{count} anotaciones"
        if counts.get("noted"):
            label += f" ({counts['noted']} con nota)"
        bits.append(label)
    if counts.get("bookmarks"):
        count = counts["bookmarks"]
        bits.append("un marcador" if count == 1 else f"{count} marcadores")
    if counts.get("journal"):
        count = counts["journal"]
        bits.append("una entrada de diario" if count == 1 else f"{count} entradas de diario")
    return _join(bits)


def _block_card(info, notes=None):
    children = []
    comps = []
    title = _clean(info.get("title")) or "Sin título"
    comps.append(_text("title", title, "title"))
    children.append("title")
    byline = _join(
        [
            _join((info.get("authors") or [])[:2], ", "),
            str(info["year"]) if info.get("year") else "",
            f"{info['pages']} págs." if info.get("pages") else "",
        ]
    )
    if byline:
        comps.append(_text("byline", byline, "caption", "muted"))
        children.append("byline")
    state_bo = info.get("bookorbit_state") or {}
    state_hc = info.get("hardcover_state") or {}
    status_bits = []
    if state_bo.get("status_label"):
        status_bits.append(state_bo["status_label"])
    elif state_hc.get("status"):
        status_bits.append(state_hc["status"])
    if info.get("progress_percent") is not None:
        status_bits.append(f"{info['progress_percent']:g} % leído")
    last_read = info.get("last_read_at") or state_bo.get("last_read_at") or state_hc.get("last_read_date")
    last_read_label = _date_es(last_read)
    if last_read_label:
        status_bits.append(f"Última lectura: {last_read_label}")
    if status_bits:
        comps.append(_text("status", _join(status_bits), "body"))
        children.append("status")
    if info.get("progress_percent") is not None:
        comps.append(
            {
                "id": "progress",
                "component": "Meter",
                "label": "Progreso",
                "value": info["progress_percent"],
                "max": 100,
            }
        )
        children.append("progress")
    facts = []
    if info.get("rating") is not None:
        count = info.get("ratings_count")
        facts.append(f"{info['rating']:g} de 5 en Hardcover" + (f" ({count} notas)" if count else ""))
    if state_hc.get("rating") is not None:
        facts.append(f"Tu nota: {state_hc['rating']:g}")
    if state_bo.get("rating") is not None and state_hc.get("rating") is None:
        facts.append(f"Tu nota en BookOrbit: {state_bo['rating']:g}")
    if facts:
        comps.append(_text("facts", _join(facts), "caption"))
        children.append("facts")
    description = _clean(info.get("description"))
    if description:
        comps.append(_text("about", _trim(description, 300), "body"))
        children.append("about")
    if notes:
        summary_text = _notes_summary(notes.get("counts") or {})
        if not summary_text and notes.get("rows"):
            summary_text = "Nota personal"
        rows = notes.get("rows") or []
        if summary_text and rows:
            items = []
            for row in rows[:6]:
                kind = row.get("kind") or ""
                chapter = row.get("chapter")
                if chapter and chapter.isdigit():
                    chapter = f"cap. {chapter}"
                at = _date_es(row.get("at"))
                details = [kind, chapter, at]
                if row.get("note"):
                    details.append(f"Nota: {_trim(row['note'], 140)}")
                items.append(
                    {
                        "title": _trim(row.get("text") or kind, 140),
                        "caption": _join([part for part in details if part], " · "),
                    }
                )
            comps.append(_text("notes_summary", summary_text, "body"))
            comps.append({"id": "notes_list", "component": "List", "items": items})
            comps.append(
                {
                    "id": "notes_disclosure",
                    "component": "Disclosure",
                    "summary": "notes_summary",
                    "children": ["notes_list"],
                    "label": "Ver",
                }
            )
            children.append("notes_disclosure")
        elif summary_text:
            comps.append(_text("notes_summary", summary_text, "caption", "muted"))
            children.append("notes_summary")
    links = []
    if info.get("hardcover_url"):
        links.append(f"[Hardcover]({info['hardcover_url']})")
    if info.get("bookorbit_url"):
        links.append(f"[Seguir leyendo en BookOrbit]({info['bookorbit_url']})")
    if links:
        comps.append(_text("links", _join(links), "caption", "muted"))
        children.append("links")
    cover = info.get("display_cover_url") or info.get("cover_url")
    if cover:
        cover_comp = {
            "id": "cover",
            "component": "Image",
            "url": cover,
            "description": f"Portada de {title}",
            "variant": "poster",
            "fit": "contain",
        }
        details = {"id": "details", "component": "Column", "children": children, "gap": "small", "weight": 1}
        return [
            {"id": "root", "component": "Row", "children": ["cover", "details"], "gap": "medium", "align": "start"},
            cover_comp,
            details,
            *comps,
        ]
    return _card_shell(children, comps)


def _message_card(title, message):
    comps = [_text("title", title, "title"), _text("body", message, "caption", "muted")]
    return _card_shell(["title", "body"], comps)


def draw_block(ctx, payload):
    object_id = payload.get("object_id")
    block_id = payload.get("block_id")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    ident = _clean(params.get("id"))
    if not object_id or not block_id:
        return None
    surface_id = f"plugin:{PLUGIN}:object.block:{block_id}"
    try:
        if ident.startswith("hc:"):
            book_id = _as_int(ident[3:])
            if book_id is None:
                raise ReadingError("La ficha no tiene un libro válido")
            info = book_info(ctx, hardcover_id=book_id)
        elif ident.startswith("bo:"):
            book_id = _as_int(ident[3:])
            if book_id is None:
                raise ReadingError("La ficha no tiene un libro válido")
            info = book_info(ctx, bookorbit_id=book_id)
        else:
            raise ReadingError("La ficha no tiene un libro válido")
        cover = info.get("cover_url")
        if info.get("bookorbit_id"):
            thumb = _bo_thumbnail(ctx, info["bookorbit_id"])
            if thumb:
                local = _save_cover(ctx, f"card-{int(info['bookorbit_id'])}", thumb[0], thumb[1])
                if local:
                    cover = local
        info["display_cover_url"] = cover
        try:
            notes = _book_card_notes(ctx, info)
        except Exception:
            notes = None
        components = _block_card(info, notes)
    except Exception as error:
        message = str(error) if isinstance(error, ReadingError) else "No pude leer la ficha del libro"
        components = _message_card("Ficha no disponible", message)
    ctx.publish_surface("object.block", components, surface_id=surface_id, target_object_id=object_id)
    return None


def _home_card(items):
    rows = []
    for item in items[:5]:
        authors = _join((item.get("authors") or [])[:1], ", ")
        progress = item.get("progress_percent")
        bits = [authors] if authors else []
        if progress is not None:
            bits.append(f"{progress:g} %")
        if item.get("progress_source") == "hardcover":
            bits.append("Hardcover")
        row = {"title": item.get("title") or "Sin título", "caption": _join(bits)}
        address = item.get("bookorbit_url") or item.get("hardcover_url")
        if address:
            row["address"] = address
        hide = _hide_context(item)
        if hide:
            event = {"name": f"{PLUGIN}.{HIDE}", "context": hide}
            row["actions"] = [{"label": HIDE_LABEL, "action": {"event": event}}]
        cover = item.get("display_cover_url")
        if cover:
            row["image"] = {"url": cover, "description": f"Portada de {item.get('title') or 'Sin título'}"}
        last_read = _date_es(item.get("last_read_at"))
        if last_read:
            row["figures"] = [f"Última lectura: {last_read}"]
        rows.append(row)
    comps = [
        _text("head", "Leyendo ahora", "title"),
        {"id": "books", "component": "List", "items": rows},
    ]
    return _card_shell(["head", "books"], comps)


def _refresh_home_quietly(ctx, hidden=None):
    try:
        sync_home(ctx, hidden)
    except Exception:
        pass


def _hide_context(item):
    """What a row's Ocultar sends: the book's BookOrbit id (what is saved) and its title (what is
    saved for a book with no id)."""
    title = _clean(item.get("title"))
    bo_id = _as_int(item.get("bookorbit_id"))
    context = {"title": _trim(title, HIDDEN_ITEM_MAX)} if title and title != "Sin título" else {}
    if bo_id is not None:
        context["bookorbit_id"] = bo_id
    return context


def hide_book(ctx, payload):
    """A row's Ocultar de «Leyendo ahora»: the book joins hidden_books (as the Settings page saves
    it) and the card is drawn again without it. The press comes from a client: only a title of at
    most 200 characters or a BookOrbit id is taken. The id is saved when there is one, so hiding
    *Dune* leaves *Dune Messiah* (the page names it by its title); else the title."""
    title = payload.get("title")
    title = _clean(title) if isinstance(title, str) else ""
    bo_id = _as_int(payload.get("bookorbit_id"))
    if bo_id is not None and bo_id < 0:
        bo_id = None
    term = str(bo_id) if bo_id is not None else title[:HIDDEN_ITEM_MAX].strip()
    if not term:
        raise ReadingError("No sé qué libro ocultar")
    saved = _hidden_saved(ctx)
    if _is_hidden_item({"title": title, "bookorbit_id": bo_id}, _hidden_terms(ctx, saved)):
        _refresh_home_quietly(ctx, saved)
        return {"done": "Ya estaba fuera de «Leyendo ahora»"}
    if len(saved) >= HIDDEN_MAX:
        return {"done": f"Ya hay {HIDDEN_MAX} libros ocultos: quita alguno en los ajustes del plugin"}
    saved = [*saved, term]
    ctx.set_config("hidden_books", saved)
    _refresh_home_quietly(ctx, saved)
    return {"done": "Oculto de «Leyendo ahora»"}


def sync_home(ctx, hidden=None):
    """Draw Leyendo ahora; ``hidden`` is hidden_books when this run changed it (ctx.config has the
    change from the next run)."""
    limit = 5
    try:
        bo_items = _bo_current_reading(ctx, limit=limit, hidden=hidden)
    except ReadingError:
        bo_items = []
        ctx.remove_surface(SURFACE_HOME)
        raise
    hidden = _hidden_terms(ctx, hidden)
    items = [item for item in bo_items if not _is_hidden_item(item, hidden)][:limit]
    if not items:
        ctx.remove_surface(SURFACE_HOME)
        return {"books": 0}
    _prepare_home_covers(ctx, items, limit=limit)
    ctx.publish_surface("glance", _home_card(items), surface_id=SURFACE_HOME)
    return {"books": len(items)}


# --- The settings page: its check, and the choices of default_list and hidden_books ---

BO_NOTHING = (
    "Nada responde en esta dirección o no es BookOrbit: revisa la dirección, que BookOrbit esté"
    " encendido y que el plugin pueda llegar a tu red local."
)
BO_KEY_REFUSED = "BookOrbit no acepta esta clave. Crea otra en BookOrbit, en Ajustes › Tú › Claves de API."
HC_TOKEN_REFUSED = (
    "Hardcover no acepta este token. Cópialo otra vez, entero, desde https://hardcover.app/account/api."
)
HC_NO_TOKEN = "Hardcover necesita su token primero: escríbelo en Token de API y vuelve a elegir."
SHELVES, MY_LISTS = "Estantes", "Tus listas"


def _bo_part(ctx):
    """BookOrbit's part of the check and the problem under the setting at fault, or None."""
    part = {"id": "bookorbit", "title": "BookOrbit", "ok": False}
    if not _clean(ctx.config.get("bookorbit_url")):
        return {**part, "says": "Sin dirección"}, {"key": "bookorbit_url", "message": "Escribe la dirección donde abres BookOrbit."}
    if not str(ctx.config.get("bookorbit_api_key") or "").strip():
        return {**part, "says": "Sin clave"}, {"key": "bookorbit_api_key", "message": "Escribe la clave de API de BookOrbit."}
    try:
        account = _bo_account(ctx, timeout=CHECK_TIMEOUT)
    except KeyRefused:
        return {**part, "says": "No acepta la clave"}, {"key": "bookorbit_api_key", "message": BO_KEY_REFUSED}
    except (Unreachable, NotFound, MissingConfig):  # no answer, not JSON, no /auth/me: not BookOrbit
        return {**part, "says": "No responde"}, {"key": "bookorbit_url", "message": BO_NOTHING}
    except Blocked as error:  # what stops it is not a setting of this page: say what is
        return {**part, "says": error.says}, None
    except ReadingError:  # busy or failing: no setting is at fault
        return {**part, "says": "Responde con un error: inténtalo en un rato"}, None
    return {**part, "ok": True, "says": f"Conectado como {_trim(account, 80)}" if account else "Conectado"}, None


def _hc_part(ctx):
    """Hardcover's part of the check and the problem under its token, or None. With no token the
    part waits and nothing is wrong: the plugin works without Hardcover."""
    part = {"id": "hardcover", "title": "Hardcover", "ok": False}
    if not _has_hc(ctx):
        return {**part, "says": "Sin token: lo de Hardcover espera"}, None
    try:
        account = _hc_account(ctx, timeout=CHECK_TIMEOUT)
    except KeyRefused:
        return {**part, "says": "No acepta el token"}, {"key": "hardcover_token", "message": HC_TOKEN_REFUSED}
    except Unreachable:
        return {**part, "says": "No responde: inténtalo en un rato"}, None
    except ReadingError:
        return {**part, "says": "Responde con un error: inténtalo en un rato"}, None
    return {**part, "ok": True, "says": f"Conectado como {_trim(account, 80)}" if account else "Conectado"}, None


def check(ctx):
    """The settings page's check: one part per service, by the id of its group, each from one
    cheap call with a short timeout, both asked side by side. Its words never carry a key, a
    token or an address."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        asked = [pool.submit(_bo_part, ctx), pool.submit(_hc_part, ctx)]
        found = [future.result() for future in asked]
    return {"parts": [part for part, _ in found], "problems": [problem for _, problem in found if problem]}


def _books(count):
    return "1 libro" if count == 1 else f"{count} libros"


def _list_options(ctx):
    """default_list's choices: the status shelf add_to_list writes to (saved by its name, as the
    default) and the owner's lists (saved by id, which add_to_list takes as it takes a name)."""
    if not _has_hc(ctx):
        raise MissingConfig(HC_NO_TOKEN)
    lists = [row for row in _hc_lists(ctx, timeout=OPTIONS_TIMEOUT) if row["id"] is not None]
    found = []
    if not any(row["name"].casefold() == DEFAULT_LIST.casefold() for row in lists):  # one of the owner's by that name wins
        found.append({"value": DEFAULT_LIST, "label": "Quiero leer", "detail": "Estante de estado", "group": SHELVES})
    for row in lists:
        label = _trim(row["name"], 120) or f"Lista {row['id']}"
        found.append({"value": str(row["id"]), "label": label, "detail": _books(row["books_count"]), "group": MY_LISTS})
    return {"options": found[:OPTIONS_MAX], "more": len(found) > OPTIONS_MAX}


def _book_options(ctx, query):
    """hidden_books' choices: every book BookOrbit has in reading, hidden ones included (so the
    page keeps their names), by the words typed; saved by BookOrbit id, shown by title."""
    rows = _bo_reading(ctx, OPTIONS_MAX, timeout=OPTIONS_TIMEOUT)
    words = query.casefold()
    found = []
    for row in rows:
        bo_id = _as_int(row.get("bookorbit_id"))
        if bo_id is None:
            continue
        title = _clean(row.get("title")) or "Sin título"
        authors = _join([a for a in (row.get("authors") or []) if a][:2], ", ")
        if words and words not in title.casefold() and words not in authors.casefold():
            continue
        option = {"value": str(bo_id), "label": _trim(title, 120)}
        if authors:
            option["detail"] = _trim(authors, 120)
        found.append(option)
    return {"options": found, "more": len(rows) >= OPTIONS_MAX}


def options(ctx, setting, query):
    """A setting's choices for the settings page, read from the service with ctx.config as typed."""
    if setting == "default_list":
        return _list_options(ctx)
    if setting == "hidden_books":
        return _book_options(ctx, query[:100])
    raise ReadingError("Ese ajuste no tiene opciones")
