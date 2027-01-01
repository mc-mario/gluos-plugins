"""PST.9: BookOrbit + Hardcover's settings as the plugin's page draws them, and a book hidden from
the card *Leyendo ahora* where the book is.

The repo's real plugin, database and runtime. Only BookOrbit is faked: ``build_opener`` (the
handler's one way out) answers as a BookOrbit with three books in reading, and no test opens a
socket.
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
from glueos.plugins import registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "bookorbit-hardcover"
BASE = "http://192.168.1.20:6718"
KEY = "bok_secret"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "0 6,18 * * *"}
HIDE: dict[str, JsonValue] = {"type": "action", "id": "hide-book"}
BOOKS = [
    {"id": 11, "title": "Staff Engineer", "authors": ["Will Larson"],
     "readStatus": {"status": "reading"}, "readingProgress": 40},
    {"id": 12, "title": "La sombra del viento", "authors": ["Carlos Ruiz Zafón"],
     "readStatus": {"status": "reading"}, "readingProgress": 12},
    {"id": 13, "title": "Dune", "authors": ["Frank Herbert"],
     "readStatus": {"status": "reading"}, "readingProgress": 80},
]  # fmt: skip


class Answer(io.BytesIO):
    headers = None

    def __enter__(self) -> "Answer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class BookOrbit:
    """What ``urllib.request.build_opener(...)`` returns: BookOrbit's API, by path."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> Answer:
        url = request.full_url
        self.asked.append(f"{request.get_method()} {url}")
        assert url.startswith(BASE + "/api/v1/"), url
        if url.endswith("/books/query"):
            return Answer(json.dumps({"items": BOOKS}).encode())
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]


@pytest.fixture
def bookorbit(monkeypatch: pytest.MonkeyPatch) -> BookOrbit:
    fake = BookOrbit()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bookorbit: BookOrbit
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_BLOBS", str(tmp_path / "blobs"))
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"bookorbit_url": BASE, "bookorbit_api_key": KEY})
    return conn


def manifest() -> dict[str, Any]:
    return json.loads((PLUGINS / ID / "plugin.json").read_text())


def run(conn: sqlite3.Connection, trigger: dict[str, JsonValue], payload: Any = None) -> Any:
    result, published = runtime.run_plugin(
        conn, ID, trigger, payload or {}, plugins_dir=PLUGINS, policy=Policy()
    )
    runtime.announce(published)
    return result


def saved(conn: sqlite3.Connection) -> dict[str, Any]:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    return {k: v for k, v in (plugin.config or {}).items() if k != "bookorbit_api_key"}


def rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    found = conn.execute(
        "SELECT json(a2ui_components) FROM surfaces WHERE surface_id = ?",
        (f"plugin:{ID}:glance",),
    ).fetchone()
    if found is None:
        return []
    (books,) = [c for c in json.loads(found[0]) if c.get("component") == "List"]
    return books["items"]


def test_the_settings_have_no_home_address_one_default_list_and_hidden_books_as_rows() -> None:
    schema = manifest()["config_schema"]
    url, hidden = schema["properties"]["bookorbit_url"], schema["properties"]["hidden_books"]
    assert "default" not in url and "bookorbit_url" in schema["required"]
    assert "http://192.168.1.20:6718" in url["description"]
    assert "contenedor" in url["description"]
    assert hidden["type"] == "array" and hidden["default"] == [] and hidden["maxItems"] == 50
    assert hidden["items"] == {"title": "Libro", "type": "string", "maxLength": 200}
    assert "tarjeta" in hidden["description"]
    handler = (PLUGINS / ID / "handler.py").read_text()
    default = schema["properties"]["default_list"]["default"]
    assert f'DEFAULT_LIST = "{default}"' in handler and '"Por leer"' not in handler
    hide = [t for t in manifest()["triggers"] if t.get("id") == "hide-book"]
    assert hide == [{"type": "action", "id": "hide-book", "command": False}]
    assert validation.validate_manifest(manifest()) == []


def test_each_row_of_the_card_carries_one_action_that_hides_its_book(
    installed: sqlite3.Connection,
) -> None:
    assert run(installed, CRON) == {"books": 3}
    shown = rows(installed)
    assert [r["title"] for r in shown] == ["Staff Engineer", "La sombra del viento", "Dune"]
    (action,) = shown[1]["actions"]
    assert action["label"] == "Ocultar de «Leyendo ahora»"
    assert action["action"]["event"] == {
        "name": f"{ID}.hide-book",
        "context": {"title": "La sombra del viento", "bookorbit_id": 12},
    }
    answer = run(installed, HIDE, action["action"]["event"]["context"])
    assert answer == {"done": "Oculto de «Leyendo ahora»"}
    assert saved(installed)["hidden_books"] == ["La sombra del viento"]
    assert [r["title"] for r in rows(installed)] == ["Staff Engineer", "Dune"]
    again = run(installed, HIDE, {"title": "La sombra del viento", "bookorbit_id": 12})
    assert again == {"done": "Ya estaba fuera de «Leyendo ahora»"}
    assert saved(installed)["hidden_books"] == ["La sombra del viento"]
    assert run(installed, CRON) == {"books": 2}  # the next run reads it from the settings


def test_a_press_takes_a_title_or_an_id_and_nothing_else(installed: sqlite3.Connection) -> None:
    run(installed, HIDE, {"bookorbit_id": 13, "other": "ignored"})
    assert saved(installed)["hidden_books"] == ["13"]
    run(installed, HIDE, {"title": "x" * 500})
    assert saved(installed)["hidden_books"] == ["13", "x" * 200]
    with pytest.raises(Exception, match="No sé qué libro ocultar"):
        run(installed, HIDE, {"title": 7})
    assert [r["title"] for r in rows(installed)] == ["Staff Engineer", "La sombra del viento"]


def test_the_text_saved_before_becomes_rows_once_and_every_book_in_it_stays_hidden(
    installed: sqlite3.Connection,
) -> None:
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None
    registry.set_config(installed, ID, {**(plugin.config or {}), "hidden_books": "Staff, 13 ;"})
    assert run(installed, CRON) == {"books": 1}  # read as saved in the run that rewrites it
    assert saved(installed)["hidden_books"] == ["Staff", "13"]
    assert [r["title"] for r in rows(installed)] == ["La sombra del viento"]
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None and validation.validate_config(plugin.manifest, plugin.config) == []
    assert run(installed, CRON) == {"books": 1}
    assert saved(installed)["hidden_books"] == ["Staff", "13"]


def test_an_empty_text_saved_before_becomes_an_empty_list(installed: sqlite3.Connection) -> None:
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None
    registry.set_config(installed, ID, {**(plugin.config or {}), "hidden_books": ""})
    assert run(installed, CRON) == {"books": 3}
    assert saved(installed)["hidden_books"] == []
