"""PST.10: BookOrbit + Hardcover's settings page checks its two services, offers the default list
from Hardcover and the books to hide from BookOrbit, and the card hides a book by its id.

The repo's real plugin, database and runtime, asked as the server asks them (``check.run`` and
``options.run``). Both services are faked: ``build_opener`` (the handler's one way out) answers as
a BookOrbit with three books in reading and as Hardcover's GraphQL, and no test opens a socket.
"""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from glueos import validation
from glueos.plugins import check, options, registry, runtime
from glueos.plugins.check import Failure
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "bookorbit-hardcover"
BASE = "http://192.168.1.20:6718"
KEY = "bok_secret_key"
TOKEN = "hc_secret_token"
HARDCOVER = "https://api.hardcover.app/v1/graphql"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "0 6,18 * * *"}
HIDE: dict[str, JsonValue] = {"type": "action", "id": "hide-book"}
BOOKS = [
    {"id": 11, "title": "Dune Messiah", "authors": ["Frank Herbert"],
     "readStatus": {"status": "reading"}, "readingProgress": 40},
    {"id": 12, "title": "La sombra del viento", "authors": ["Carlos Ruiz Zafón"],
     "readStatus": {"status": "reading"}, "readingProgress": 12},
    {"id": 13, "title": "Dune", "authors": ["Frank Herbert"],
     "readStatus": {"status": "reading"}, "readingProgress": 80},
]  # fmt: skip
LISTS = [
    {"id": 501, "name": "Por leer", "books_count": 42, "slug": "por-leer"},
    {"id": 502, "name": "Regalos", "books_count": 1, "slug": "regalos"},
]


class Answer(io.BytesIO):
    headers = None

    def __enter__(self) -> "Answer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def refused(url: str, code: int, said: bytes = b"{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "No", {}, io.BytesIO(said))  # type: ignore[arg-type]


class Services:
    """What ``urllib.request.build_opener(...)`` returns: BookOrbit's API by path and Hardcover's
    GraphQL by query, each taking one key; ``bookorbit`` and ``hardcover`` say how each behaves."""

    def __init__(self) -> None:
        self.bookorbit = "ok"  # ok | down | not-bookorbit | keys-off | fenced
        self.hardcover = "ok"  # ok | down
        self.asked: list[str] = []
        self.timeouts: list[float | None] = []

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> Answer:
        url = request.full_url
        self.timeouts.append(timeout)
        auth = request.get_header("Authorization")
        if url == HARDCOVER:
            query = json.loads(request.data or b"{}")["query"]  # type: ignore[arg-type]
            self.asked.append("hardcover " + ("lists" if "lists" in query else "me"))
            if self.hardcover == "down":
                raise urllib.error.URLError("unreachable")
            if auth != f"Bearer {TOKEN}":
                said = {"errors": [{"message": "Unable to verify token"}]}
                return Answer(json.dumps(said).encode())
            me = {"id": 1, "username": "mario", "lists": LISTS}
            return Answer(json.dumps({"data": {"me": [me]}}).encode())
        assert url.startswith(BASE + "/api/v1/"), url
        self.asked.append(f"bookorbit {url[len(BASE) + 7 :]}")
        if self.bookorbit == "down":
            raise urllib.error.URLError("unreachable")
        if self.bookorbit == "not-bookorbit":
            return Answer(b"<html>a router</html>")
        if self.bookorbit == "keys-off":
            raise refused(url, 403, b'{"code": "api_keys_disabled"}')
        if self.bookorbit == "fenced":
            raise refused(url, 403, b'{"message": "local network not allowed"}')
        if auth != f"Bearer {KEY}":
            raise refused(url, 401)
        if url.endswith("/auth/me"):
            return Answer(json.dumps({"user": {"username": "mario.bo"}}).encode())
        if url.endswith("/books/query"):
            return Answer(json.dumps({"items": BOOKS}).encode())
        raise refused(url, 404)


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Services:
    fake = Services()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, services: Services
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_BLOBS", str(tmp_path / "blobs"))
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(
        conn, ID, {"bookorbit_url": BASE, "bookorbit_api_key": KEY, "hardcover_token": TOKEN}
    )
    return conn


def manifest() -> dict[str, Any]:
    return json.loads((PLUGINS / ID / "plugin.json").read_text())


def settings(conn: sqlite3.Connection, **typed: Any) -> dict[str, Any]:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    return {**(plugin.config or {}), **typed}


def checked(conn: sqlite3.Connection, **typed: Any) -> check.Check:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in settings(conn, **typed).items() if v is not None}
    return check.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def choices(conn: sqlite3.Connection, setting: str, query: str = "", **typed: Any) -> Any:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in settings(conn, **typed).items() if v is not None}
    found = options.run(conn, plugin, config, setting, query, plugins_dir=PLUGINS, policy=Policy())
    return found if isinstance(found, Failure) else found.model_dump(exclude_none=True)


def parts(found: check.Check) -> dict[str, tuple[bool, str]]:
    return {p.id: (p.ok, p.says) for p in found.parts}


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def run(conn: sqlite3.Connection, trigger: dict[str, JsonValue], payload: Any = None) -> Any:
    result, published = runtime.run_plugin(
        conn, ID, trigger, payload or {}, plugins_dir=PLUGINS, policy=Policy()
    )
    runtime.announce(published)
    return result


def card_titles(conn: sqlite3.Connection) -> list[str]:
    found = conn.execute(
        "SELECT json(a2ui_components) FROM surfaces WHERE surface_id = ?",
        (f"plugin:{ID}:glance",),
    ).fetchone()
    if found is None:
        return []
    (books,) = [c for c in json.loads(found[0]) if c.get("component") == "List"]
    return [row["title"] for row in books["items"]]


def test_the_page_has_three_groups_a_check_and_two_settings_with_choices() -> None:
    m = manifest()
    assert m["version"] == "0.6.0" and m["requires"] == {"gluos": ">=1.10.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"] and {"type": "options"} in m["triggers"]
    page = m["config_page"]
    assert [(g["id"], g["title"], g["settings"]) for g in page["groups"]] == [
        ("bookorbit", "BookOrbit", ["bookorbit_url", "bookorbit_api_key"]),
        ("hardcover", "Hardcover", ["hardcover_token", "default_list"]),
        ("leyendo", "Leyendo ahora", ["hidden_books"]),
    ]
    assert page["settings"] == {
        "default_list": {"options": {"other": True}},
        "hidden_books": {"options": {"search": True, "other": True}},
    }
    props = m["config_schema"]["properties"]
    titles = [props[k]["title"] for k in ("bookorbit_url", "bookorbit_api_key", "hardcover_token")]
    assert titles == ["Dirección", "Clave de API", "Token de API"]
    assert "https://hardcover.app/account/api" in props["hardcover_token"]["description"]
    assert "README" not in m["description"]
    assert "BookOrbit" in m["description"] and "Hardcover" in m["description"]
    assert m["capabilities"] == [
        "external:hardcover_write",
        "files:write",
        "surfaces:glance",
        "surfaces:object.block",
    ]
    assert validation.validate_manifest(m) == []


def test_both_services_answer_each_with_whom(
    installed: sqlite3.Connection, services: Services
) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert parts(found) == {
        "bookorbit": (True, "Conectado como mario.bo"),
        "hardcover": (True, "Conectado como mario"),
    }
    assert [p.title for p in found.parts] == ["BookOrbit", "Hardcover"]
    assert sorted(services.asked) == ["bookorbit /auth/me", "hardcover me"]
    assert services.timeouts and max(t or 99 for t in services.timeouts) <= 8


def test_a_refused_key_is_a_problem_under_the_key(installed: sqlite3.Connection) -> None:
    found = checked(installed, bookorbit_api_key="bok_wrong")
    assert not found.ok
    assert parts(found)["bookorbit"] == (False, "No acepta la clave")
    assert list(problems(found)) == ["bookorbit_api_key"]
    assert "bok_wrong" not in found.model_dump_json()


@pytest.mark.parametrize("behaves", ["down", "not-bookorbit"])
def test_nothing_answering_or_not_bookorbit_is_a_problem_under_the_address(
    installed: sqlite3.Connection, services: Services, behaves: str
) -> None:
    services.bookorbit = behaves
    found = checked(installed)
    assert parts(found)["bookorbit"] == (False, "No responde")
    assert parts(found)["hardcover"] == (True, "Conectado como mario")
    assert list(problems(found)) == ["bookorbit_url"]
    assert BASE not in found.model_dump_json() and "192.168" not in found.model_dump_json()


@pytest.mark.parametrize(
    ("behaves", "says"),
    [
        ("keys-off", "Tiene las claves de API desactivadas: actívalas en BookOrbit"),
        ("fenced", "Gluos no le deja llegar a tu red local: enciende el permiso de red del plugin"),
    ],
)
def test_what_stops_bookorbit_is_said_when_no_setting_is_at_fault(
    installed: sqlite3.Connection, services: Services, behaves: str, says: str
) -> None:
    services.bookorbit = behaves
    found = checked(installed)
    assert parts(found)["bookorbit"] == (False, says)
    assert problems(found) == {}


def test_no_token_waits_without_a_problem(
    installed: sqlite3.Connection, services: Services
) -> None:
    found = checked(installed, hardcover_token=None)
    assert parts(found)["hardcover"] == (False, "Sin token: lo de Hardcover espera")
    assert found.problems == [] and not found.ok
    assert "hardcover me" not in services.asked


def test_a_refused_token_is_a_problem_under_the_token(installed: sqlite3.Connection) -> None:
    found = checked(installed, hardcover_token="hc_wrong_token")
    assert parts(found)["hardcover"] == (False, "No acepta el token")
    assert parts(found)["bookorbit"][0] is True
    assert list(problems(found)) == ["hardcover_token"]
    assert "https://hardcover.app/account/api" in problems(found)["hardcover_token"]
    assert "hc_wrong_token" not in found.model_dump_json()


def test_hardcover_down_is_no_fault_of_the_token(
    installed: sqlite3.Connection, services: Services
) -> None:
    services.hardcover = "down"
    found = checked(installed)
    assert parts(found)["hardcover"] == (False, "No responde: inténtalo en un rato")
    assert found.problems == []


def test_the_check_saves_nothing(installed: sqlite3.Connection) -> None:
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None
    registry.set_config(installed, ID, {**(plugin.config or {}), "hidden_books": "Dune"})
    checked(installed, hidden_books="Dune")
    choices(installed, "hidden_books", hidden_books="Dune")
    assert settings(installed)["hidden_books"] == "Dune"  # only a run of its own rewrites it


def test_the_default_list_offers_the_shelf_and_the_lists_by_id(
    installed: sqlite3.Connection,
) -> None:
    assert choices(installed, "default_list") == {
        "options": [
            {"value": "Want to read", "label": "Quiero leer", "detail": "Estante de estado",
             "group": "Estantes"},
            {"value": "501", "label": "Por leer", "detail": "42 libros", "group": "Tus listas"},
            {"value": "502", "label": "Regalos", "detail": "1 libro", "group": "Tus listas"},
        ],
        "more": False,
    }  # fmt: skip


def test_the_default_list_needs_the_token_first(installed: sqlite3.Connection) -> None:
    found = choices(installed, "default_list", hardcover_token=None)
    assert isinstance(found, Failure) and not found.unreadable
    assert found.words == (
        "Hardcover necesita su token primero: escríbelo en Token de API y vuelve a elegir."
    )


def test_the_books_in_reading_are_offered_by_id_and_searched(
    installed: sqlite3.Connection,
) -> None:
    every = choices(installed, "hidden_books")
    assert every["options"] == [
        {"value": "11", "label": "Dune Messiah", "detail": "Frank Herbert"},
        {"value": "12", "label": "La sombra del viento", "detail": "Carlos Ruiz Zafón"},
        {"value": "13", "label": "Dune", "detail": "Frank Herbert"},
    ]
    dune = choices(installed, "hidden_books", "dune")["options"]
    assert [o["value"] for o in dune] == ["11", "13"]
    zafon = choices(installed, "hidden_books", "zafón")["options"]
    assert [o["value"] for o in zafon] == ["12"]
    hidden = choices(installed, "hidden_books", hidden_books=["13"])["options"]
    assert [o["value"] for o in hidden] == ["11", "12", "13"]  # a hidden one keeps its name


def test_the_card_hides_by_id_so_dune_leaves_dune_messiah(installed: sqlite3.Connection) -> None:
    assert run(installed, CRON) == {"books": 3}
    run(installed, HIDE, {"title": "Dune", "bookorbit_id": 13})
    assert settings(installed)["hidden_books"] == ["13"]
    assert card_titles(installed) == ["Dune Messiah", "La sombra del viento"]


def test_rows_saved_as_titles_keep_hiding_as_before(installed: sqlite3.Connection) -> None:
    registry.set_config(installed, ID, settings(installed, hidden_books=["sombra"]))
    assert run(installed, CRON) == {"books": 2}
    assert card_titles(installed) == ["Dune Messiah", "Dune"]
    registry.set_config(installed, ID, settings(installed, hidden_books=["dune"]))
    assert run(installed, CRON) == {"books": 1}  # a title hides every book it is part of
    assert card_titles(installed) == ["La sombra del viento"]


def test_a_list_saved_by_id_is_added_to_and_a_gone_one_is_not_made(
    installed: sqlite3.Connection, services: Services
) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("bh_handler", PLUGINS / ID / "handler.py")
    assert spec and spec.loader
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    class Ctx:
        config = {"hardcover_token": TOKEN, "default_list": "999"}

        def gate(self, kind: str) -> Any:
            return type("Verdict", (), {"verdict": "allow"})()

    answer = handler.add_to_list(Ctx(), 7, "999")
    assert answer["added"] is False and answer["list_found"] is False
    assert services.asked == ["hardcover lists"]  # no list made named 999


MENTION: dict[str, JsonValue] = {"type": "mentions"}


def test_opened_with_no_words_the_menu_offers_the_books_being_read(
    installed: sqlite3.Connection, services: Services
) -> None:
    offered = run(installed, MENTION, {"q": ""})["entries"]
    assert [e["title"] for e in offered] == ["Dune Messiah", "La sombra del viento", "Dune"]
    assert offered[0]["id"] == "bo:11"
    assert offered[0]["subtitle"] == "Frank Herbert · en tu BookOrbit"
    assert offered[0]["place"] == {"label": "Insertar ficha", "view": "book",
                                   "params": {"id": "bo:11"}}  # fmt: skip
    assert "hardcover me" in services.asked  # Hardcover's Leyendo is asked too


def test_opened_with_no_words_services_down_or_refusing_offer_nothing(
    installed: sqlite3.Connection, services: Services
) -> None:
    services.bookorbit = services.hardcover = "down"
    assert run(installed, MENTION, {"q": ""}) == {"entries": []}
    services.bookorbit, services.hardcover = "keys-off", "ok"
    assert run(installed, MENTION, {"q": ""}) == {"entries": []}
