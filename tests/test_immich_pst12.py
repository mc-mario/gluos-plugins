"""PST.12 (gluos #3179): immich-daily-photo's page says whether the address, the key and the
album work, and offers the albums the key reads as the choices of ``album_id``.

The repo's real plugin, database and runtime, and the core's own check and options runs (what the
page asks); only Immich's HTTP edge is faked, by ``FakeImmich`` of ``test_immich_daily_photo``.
"""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from glueos.plugins import check as checks
from glueos.plugins import options as choices
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.test_immich_daily_photo import (
    ALBUM,
    BASE,
    CONFIG,
    ID,
    KEY,
    PLUGINS,
    FakeImmich,
    FakeResponse,
)

OTHER = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
ALBUMS = [
    {"id": ALBUM, "albumName": "Holidays", "assetCount": 214, "shared": False},
    {"id": OTHER.upper(), "albumName": "  Family   dinners ", "assetCount": 1, "shared": True},
    {"id": "not-an-id", "albumName": "Broken"},
]


def manifest() -> dict[str, Any]:
    return json.loads((PLUGINS / ID / "plugin.json").read_text())


@pytest.fixture
def immich(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeImmich:
    fake = FakeImmich()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("a real connection"))
    monkeypatch.setenv("GLUEOS_BLOBS", str(tmp_path / "blobs"))
    return fake


@pytest.fixture
def on(conn: sqlite3.Connection, immich: FakeImmich, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    registry.install(conn, manifest())
    registry.enable(conn, ID, dict(CONFIG))
    immich.albums = [dict(a) for a in ALBUMS]


def check(conn: sqlite3.Connection, **typed: Any) -> checks.Check:
    plugin, config = checks.prepare(conn, ID, None, typed or None)
    return checks.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def offered(conn: sqlite3.Connection, query: str = "", **typed: Any) -> Any:
    body = choices.OptionsIn(setting="album_id", query=query, config=typed or None)
    plugin, config = choices.prepare_options(conn, ID, None, body)
    return choices.run(conn, plugin, config, "album_id", query, plugins_dir=PLUGINS,
                       policy=Policy())  # fmt: skip


def http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(BASE + "/api/albums", code, "error", {}, io.BytesIO(body))  # type: ignore[arg-type]


def test_the_page_groups_the_three_and_offers_the_albums() -> None:
    found = manifest()
    assert found["version"] == "0.3.0" and found["requires"]["gluos"] == ">=1.9.0 <2.0.0"
    assert {"type": "check"} in found["triggers"] and {"type": "options"} in found["triggers"]
    props = found["config_schema"]["properties"]
    assert [props[k]["title"] for k in ("base_url", "album_id", "api_key")] == [
        "Immich address", "Album", "API key"]  # fmt: skip
    assert found["config_schema"]["required"] == ["base_url", "album_id", "api_key"]
    assert found["config_page"] == {
        "groups": [{"id": "immich", "title": "Immich",
                    "settings": ["base_url", "api_key", "album_id"]}],
        "settings": {"album_id": {"options": {"search": True, "other": True}}},
    }  # fmt: skip
    assert choices.manifest_problems(found) == []
    assert found["capabilities"] == ["surfaces:glance", "files:write", "records:read",
                                     "records:write"]  # fmt: skip


def test_the_check_says_it_is_connected_and_what_the_album_holds(
    conn: sqlite3.Connection, on: None, immich: FakeImmich
) -> None:
    said = check(conn)
    assert said.ok is True and said.problems == []
    (part,) = said.parts
    assert (part.id, part.title) == ("immich", "Immich")  # the group's state
    assert part.says == "Connected, 2 albums. Holidays has 214 photos"
    (request,) = immich.requests
    assert request.full_url == BASE + "/api/albums" and request.get_method() == "GET"
    assert request.unredirected_hdrs["X-api-key"] == KEY
    assert immich.timeouts == [8]


def test_an_album_it_cannot_see_is_a_problem_under_the_album(
    conn: sqlite3.Connection, on: None
) -> None:
    said = check(conn, **{**CONFIG, "album_id": "99999999-0000-4000-8000-000000000000"})
    assert said.ok is False and said.parts[0].says == (
        "Connected, but the album chosen is not among the 2 albums it sees")  # fmt: skip
    assert [p.key for p in said.problems] == ["album_id"]


@pytest.mark.parametrize(
    ("reply", "key", "says"),
    [
        (OSError("timed out"), "base_url", "Nothing answers at this address"),
        (urllib.error.URLError(ConnectionRefusedError()), "base_url",
         "Nothing answers at this address"),
        (b"<html>Welcome to nginx</html>", "base_url", "This address answers, but not as Immich"),
        (http_error(404, b"<html>Not found</html>"), "base_url",
         "This address answers, but not as Immich"),
        (http_error(401, b'{"message":"Invalid API key","statusCode":401}'), "api_key",
         "Immich did not take the key"),
        (http_error(403, b'{"message":"Missing required permission: album.read"}'), "api_key",
         "The key lacks a permission"),
        (http_error(500, b'{"message":"Internal server error"}'), None,
         "Immich answered HTTP 500: Internal server error"),
        (FakeResponse(b"[]", "https://login.example.test/"), "base_url",
         "This address sends elsewhere"),
    ],
)  # fmt: skip
def test_the_check_names_the_setting_at_fault_without_the_key_or_the_address(
    conn: sqlite3.Connection, on: None, immich: FakeImmich, reply: Any, key: str | None, says: str
) -> None:
    immich.albums = reply
    said = check(conn)
    assert said.ok is False and said.parts[0].says == says
    assert [p.key for p in said.problems] == ([key] if key else [])
    text = json.dumps(said.model_dump())
    assert KEY not in text and "photos.example.test" not in text
    if key == "api_key" and "permission" in says:
        assert "album.read" in said.problems[0].message


def test_the_key_typed_is_checked_before_it_is_saved(
    conn: sqlite3.Connection, on: None, immich: FakeImmich
) -> None:
    check(conn, **{**CONFIG, "api_key": "another-key-typed"})
    assert immich.requests[-1].unredirected_hdrs["X-api-key"] == "another-key-typed"
    _, config = checks.prepare(conn, ID, None)
    assert config["api_key"] == KEY


def test_the_options_are_the_albums_filtered_by_the_words_typed(
    conn: sqlite3.Connection, on: None
) -> None:
    got = offered(conn)
    assert [(o.value, o.label, o.detail) for o in got.options] == [
        (ALBUM, "Holidays", "214 photos"),
        (OTHER, "Family dinners", "one photo"),
    ]  # an album without a real id is left out, a name's spaces are tidied
    assert got.more is False
    assert [o.value for o in offered(conn, "FAMILY").options] == [OTHER]
    assert offered(conn, "nothing like it").options == []


def test_a_refused_key_answers_no_options_but_words_for_the_owner(
    conn: sqlite3.Connection, on: None, immich: FakeImmich
) -> None:
    immich.albums = http_error(401, b'{"message":"Invalid API key"}')
    got = offered(conn)
    assert isinstance(got, choices.Failure)
    said = "Immich did not take this key: make a new one under Account settings, API keys."
    assert got.words == said


def test_an_album_id_pasted_by_hand_still_shows_its_photo(
    conn: sqlite3.Connection,
    on: None,
    immich: FakeImmich,
) -> None:
    immich.albums = []  # not offered: saved as typed (other), read as before
    registry.enable(conn, ID, {**CONFIG, "album_id": ALBUM.upper()})
    result, _ = runtime.run_plugin(
        conn, ID, {"type": "action", "id": "refresh"}, {}, plugins_dir=PLUGINS, policy=Policy(),
        at=datetime(2026, 12, 8, 9, 30, tzinfo=UTC),
    )  # fmt: skip
    assert result["downloaded"] is True
    assert not [r for r in immich.requests if r.full_url.endswith("/api/albums")]
