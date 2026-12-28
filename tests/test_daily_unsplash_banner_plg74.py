"""PLG.74: plugins/daily-unsplash-banner puts a random landscape photo from Unsplash on Home each
morning, picsum.photos when Unsplash does not answer, and keeps the recent ones for the assistant.

The repo's real plugin, database and runtime; the only fake is the outbound HTTP call
(``urllib.request.urlopen``), so no test touches the network.
"""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from glueos import validation
from glueos.domain import cmd
from glueos.mcp_tools import list_tools, stdio
from glueos.plugins import health, registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "daily-unsplash-banner"
SURFACE = f"plugin:{ID}:banner"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "35 7 * * *"}
REFRESH: dict[str, JsonValue] = {"type": "action", "id": "refresh"}
JPEG = b"\xff\xd8\xff\xe0 a landscape"
PNG = b"\x89PNG\r\n\x1a\n a fallback"


def photo(ident: str, alt: str | None = "Mountains at dawn") -> dict[str, Any]:
    return {
        "id": ident,
        "alt_description": alt,
        "urls": {"regular": f"https://images.unsplash.com/photo-{ident}?w=1080"},
        "links": {"html": f"https://unsplash.com/photos/{ident}"},
    }


class Response(io.BytesIO):
    def __init__(self, url: str, body: bytes) -> None:
        super().__init__(body)
        self.status, self.url = 200, url

    def geturl(self) -> str:
        return self.url


class FakeWeb:
    """Unsplash's web API, its CDN and picsum: each address answers with ``pages[address]``, a
    status code to refuse with, or the first photo of ``unsplash`` for the random photo."""

    def __init__(self) -> None:
        self.unsplash: Any = [photo("abc123")]
        self.images: dict[str, Any] = {"images.unsplash.com": JPEG, "picsum.photos": PNG}
        self.asked: list[str] = []

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Response:
        url = request.full_url
        self.asked.append(url)
        if url.startswith("https://unsplash.com/napi/photos/random?"):
            answer = self.unsplash
            if isinstance(answer, int):
                raise urllib.error.HTTPError(url, answer, "Error", Message(), io.BytesIO(b""))
            return Response(url, json.dumps(answer).encode())
        host = url.split("/")[2]
        body = self.images[host]
        if isinstance(body, int):
            raise urllib.error.HTTPError(url, body, "Error", Message(), io.BytesIO(b""))
        return Response(url, body)


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> FakeWeb:
    fake = FakeWeb()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def on(conn: sqlite3.Connection, web: FakeWeb, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"keep_limit": 2})


def run(conn: sqlite3.Connection, trigger: dict[str, JsonValue]) -> Any:
    result, published = runtime.run_plugin(
        conn, ID, trigger, {}, plugins_dir=PLUGINS, policy=Policy()
    )
    runtime.announce(published)
    return result


def banner(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT json(a2ui_components) FROM surfaces WHERE surface_id = ?", (SURFACE,)
    ).fetchone()
    components = json.loads(row[0])
    assert validation.validate_surface({"slot": "glance", "components": components}) == []
    (image,) = [c for c in components if c["component"] == "Image"]
    return image


def recent(conn: sqlite3.Connection, **args: Any) -> Any:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    name = f"{ID.replace('-', '_')}__recent_photos"
    msg = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None and not answer["result"]["isError"], answer
    return json.loads(answer["result"]["content"][0]["text"])


def history(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return recent(conn, limit=50)["items"]


def test_the_manifest_is_valid_and_the_core_has_it_as_a_vector() -> None:
    from tests.conftest import CORE

    doc = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert doc["capabilities"] == ["surfaces:glance", "files:write", "records:read",
                                   "records:write"]  # fmt: skip
    vector = CORE / "schemas" / "vectors" / "plugin-manifest" / "valid" / f"{ID}.json"
    assert json.loads(vector.read_text()) == doc


def test_the_morning_run_shows_unsplashs_photo_and_keeps_it(
    conn: sqlite3.Connection, on: None, web: FakeWeb
) -> None:
    result = run(conn, CRON)
    assert (result["source"], result["fresh"]) == ("unsplash", True)
    image = banner(conn)
    assert image["url"].startswith(f"/api/v1/plugins/{ID}/files/banner-")
    assert image["description"] == "Mountains at dawn" and image["fit"] == "cover"
    (kept,) = history(conn)
    assert kept["source"] == "unsplash" and kept["link"] == "https://unsplash.com/photos/abc123"


def test_a_second_morning_run_the_same_day_downloads_nothing(
    conn: sqlite3.Connection, on: None, web: FakeWeb
) -> None:
    run(conn, CRON)
    asked = len(web.asked)
    assert run(conn, CRON)["fresh"] is False and len(web.asked) == asked
    assert banner(conn)["description"] == "Mountains at dawn"


def test_refresh_brings_another_photo_and_keeps_only_the_newest_files(
    conn: sqlite3.Connection, on: None, web: FakeWeb
) -> None:
    run(conn, CRON)
    web.unsplash = [photo("def456", alt=None)]
    run(conn, REFRESH)
    assert banner(conn)["description"] == "Una foto horizontal al azar de Unsplash."
    (kept,) = history(conn)  # one per day: the refresh replaced today's
    assert kept["link"] == "https://unsplash.com/photos/def456"


@pytest.mark.parametrize("unsplash", [503, {"not": "a list"}, [{"id": "x"}], [photo("a", None)]])
def test_without_a_photo_from_unsplash_picsum_fills_the_day(
    conn: sqlite3.Connection, on: None, web: FakeWeb, unsplash: Any
) -> None:
    web.unsplash = unsplash
    if isinstance(unsplash, list) and unsplash and "urls" in unsplash[0]:
        web.images["images.unsplash.com"] = b"<html>not a picture</html>"
    result = run(conn, CRON)
    assert result["source"] == "picsum" and result["unsplash_error"]
    assert banner(conn)["url"].startswith(f"/api/v1/plugins/{ID}/files/")
    (kept,) = history(conn)
    assert kept["source"] == "picsum" and kept["link"].startswith("https://picsum.photos/seed/")


def test_when_neither_answers_nothing_changes_and_the_plugin_says_so(
    conn: sqlite3.Connection, on: None, web: FakeWeb
) -> None:
    web.unsplash, web.images["picsum.photos"] = 503, 503
    with pytest.raises(RuntimeError, match="descarga de la foto: HTTP 503"):
        run(conn, CRON)
    shown = conn.execute("SELECT 1 FROM surfaces WHERE surface_id = ?", (SURFACE,)).fetchone()
    assert shown is None
    assert health.plugin_health(conn, ID).state == "failed"


def test_recent_photos_says_how_many_it_read(
    conn: sqlite3.Connection, on: None, web: FakeWeb
) -> None:
    assert recent(conn) == {"done": "Historial leído: 0 fotos.", "items": []}
    run(conn, CRON)
    said = recent(conn)
    assert said["done"] == "Historial leído: 1 foto." and said["items"][0]["image"]
