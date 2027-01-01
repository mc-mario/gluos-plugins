"""PST.12 (gluos #3179): weather-daily's place is searched by name on its settings page, with
Open-Meteo's own place search; a choice fills the latitude and longitude, and a place typed by
hand works as before.

The repo's real plugin, database and runtime, and the core's own options run (what the page
asks); only the outbound call is faked (``urllib.request.urlopen``).
"""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from glueos.plugins import options as choices
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.test_weather_plugin import ID, PLACE, PLUGINS, answer

SEARCH = {
    "results": [
        {"id": 3128760, "name": "Barcelona", "latitude": 41.38879, "longitude": 2.15899,
         "elevation": 47.0, "feature_code": "PPLA", "country_code": "ES", "admin1": "Catalonia",
         "admin2": "Barcelona", "timezone": "Europe/Madrid", "population": 1620343,
         "country": "Spain"},
        {"id": 3645528, "name": "Barcelona", "latitude": 10.13625, "longitude": -64.68618,
         "country_code": "VE", "admin1": "Anzoátegui", "country": "Venezuela"},
        {"id": 1, "name": "Nowhere", "latitude": "north", "longitude": 2.0},
        {"id": 2, "name": "Monaco", "latitude": 43.73333, "longitude": 7.41667,
         "country": "Monaco"},
    ],
    "generationtime_ms": 0.9,
}  # fmt: skip


class Response(io.BytesIO):
    status = 200


class FakeOpenMeteo:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.search: Any = SEARCH

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.urls.append(request.full_url)
        url = urlsplit(request.full_url)
        if url.netloc == "api.open-meteo.com":
            return Response(json.dumps(answer()).encode())
        assert (url.netloc, url.path) == ("geocoding-api.open-meteo.com", "/v1/search")
        assert timeout is not None and timeout <= 5
        if isinstance(self.search, BaseException):
            raise self.search
        return Response(self.search if isinstance(self.search, bytes) else
                        json.dumps(self.search).encode())  # fmt: skip


@pytest.fixture
def meteo(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> FakeOpenMeteo:
    fake = FakeOpenMeteo()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("a real connection"))
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, dict(PLACE))
    return fake


def offered(conn: sqlite3.Connection, query: str) -> Any:
    body = choices.OptionsIn(setting="place_name", query=query)
    plugin, config = choices.prepare_options(conn, ID, None, body)
    return choices.run(conn, plugin, config, "place_name", query, plugins_dir=PLUGINS,
                       policy=Policy())  # fmt: skip


def test_the_place_is_searched_by_name_and_the_coordinates_stay_typed_too() -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert manifest["version"] == "0.11.0" and manifest["requires"]["gluos"] == ">=1.9.0 <2.0.0"
    assert {"type": "options"} in manifest["triggers"]
    assert {"type": "check"} not in manifest["triggers"]
    assert manifest["config_page"] == {
        "settings": {"place_name": {"options": {"search": True, "other": True}}}}  # fmt: skip
    schema = manifest["config_schema"]
    assert schema["required"] == ["place_name", "latitude", "longitude"]
    assert "geocoding-api.open-meteo.com" in manifest["description"]
    assert manifest["capabilities"] == ["surfaces:glance"]
    assert choices.manifest_problems(manifest) == []


def test_each_place_found_is_its_name_and_fills_the_coordinates(
    conn: sqlite3.Connection, meteo: FakeOpenMeteo
) -> None:
    got = offered(conn, "  barce lona ")
    assert [(o.value, o.label, o.detail, o.sets) for o in got.options] == [
        ("Barcelona", "Barcelona, Catalonia, Spain", None,
         {"latitude": 41.3888, "longitude": 2.159}),
        ("Barcelona", "Barcelona, Anzoátegui, Venezuela", None,
         {"latitude": 10.1363, "longitude": -64.6862}),
        ("Monaco", "Monaco", None, {"latitude": 43.7333, "longitude": 7.4167}),
    ]  # fmt: skip  # one without real coordinates is left out; a repeated name is said once
    (url,) = meteo.urls
    asked = {"name": ["barce lona"], "count": ["10"], "language": ["en"], "format": ["json"]}
    assert parse_qs(urlsplit(url).query) == asked


def test_no_words_typed_answers_no_places_and_asks_nothing(
    conn: sqlite3.Connection, meteo: FakeOpenMeteo
) -> None:
    got = offered(conn, "   ")
    assert not isinstance(got, choices.Failure) and got.options == []
    assert meteo.urls == []


def test_no_place_found_is_no_choice(conn: sqlite3.Connection, meteo: FakeOpenMeteo) -> None:
    meteo.search = {"generationtime_ms": 0.3}  # Open-Meteo leaves "results" out
    assert offered(conn, "Xqzzy").options == []


@pytest.mark.parametrize(
    "reply",
    [
        urllib.error.URLError(ConnectionRefusedError()),
        OSError("timed out"),
        urllib.error.HTTPError("x", 502, "Bad Gateway", {}, io.BytesIO(b"")),  # type: ignore[arg-type]
        b"<html>busy</html>",
    ],
)
def test_a_search_that_does_not_answer_says_to_type_the_coordinates(
    conn: sqlite3.Connection, meteo: FakeOpenMeteo, reply: Any
) -> None:
    meteo.search = reply
    got = offered(conn, "Madrid")
    assert isinstance(got, choices.Failure)
    assert got.words == ("The place search did not answer: try again in a while, or type the"
                         " latitude and longitude")  # fmt: skip


def test_a_place_typed_by_hand_still_shows_its_weather(
    conn: sqlite3.Connection, meteo: FakeOpenMeteo
) -> None:
    registry.enable(conn, ID, {"place_name": "Casa", "latitude": 40.5, "longitude": -3.9})
    result, _ = runtime.run_plugin(conn, ID, {"type": "action", "id": "refresh"}, {},
                                   plugins_dir=PLUGINS, policy=Policy())  # fmt: skip
    assert result["configured"] is True
    (url,) = meteo.urls
    asked = parse_qs(urlsplit(url).query)
    assert (asked["latitude"], asked["longitude"]) == (["40.5"], ["-3.9"])
