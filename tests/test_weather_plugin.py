"""PLG.15: the weather-daily plugin, and plugins discovered under ``plugins/examples``.

The repo's real ``plugins/`` folder, database, app and Huey; the only fake is the outbound HTTP
call (``urllib.request.urlopen``), so no test touches the network.
"""

import email.message
import io
import json
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import JsonValue

from glueos import agentic, validation
from glueos.app import app
from glueos.domain.glance import GLANCE_ID
from glueos.plugins import health as health_mod
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from glueos.schemas import RunRow
from glueos.validation import ProblemError
from tests.conftest import CORE, connect_ws, enable_unchecked
from tests.test_plugin_rescan import fire

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "weather-daily"
FOLDER = PLUGINS / ID
SURFACE = f"plugin:{ID}:today"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "0 6,12,18 * * *"}
REFRESH: dict[str, JsonValue] = {"type": "action", "id": "refresh"}
PLACE: dict[str, JsonValue] = {"place_name": "Madrid", "latitude": 40.42, "longitude": -3.7}


def today_utc() -> str:
    return datetime.now(UTC).date().isoformat()


def day_after(days: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).isoformat()


def weekday(days: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=days)).strftime("%a")


def answer(**daily: Any) -> dict[str, Any]:
    """An Open-Meteo answer for today in a UTC+0 place, fields overridable."""
    return {
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "daily": {
            "time": [today_utc()],
            "weather_code": [61],
            "temperature_2m_max": [14.4],
            "temperature_2m_min": [8.6],
            "precipitation_probability_max": [60],
            **daily,
        },
    }


def hour_after(hours: int) -> str:
    """The hour ``hours`` from the current one, on the clock of a UTC+0 place."""
    return (datetime.now(UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:00")


def next_hours(**hourly: Any) -> dict[str, Any]:
    """Open-Meteo's hourly section: the current hour and the next three."""
    return {
        "time": [hour_after(n) for n in range(4)],
        "temperature_2m": [12.4, 13.2, 11.6, -0.4],
        "weather_code": [2, 61, 3, 0],
        "precipitation_probability": [10, 80, 20, 19],
        **hourly,
    }


def four_days(**daily: Any) -> dict[str, Any]:
    """An answer with today, the next three days and the readings of right now."""
    found = answer(**{
        "time": [day_after(n) for n in range(4)],
        "weather_code": [2, 61, 3, 0],
        "temperature_2m_max": [14.4, 12.1, 10.8, 13.0],
        "temperature_2m_min": [6.2, 7.4, 4.9, 3.1],
        "precipitation_probability_max": [10, 80, 20, 19],
        "wind_speed_10m_max": [18.2, 25.0, 12.0, 9.0],
        **daily,
    })  # fmt: skip
    found["current"] = {
        "temperature_2m": 12.4,
        "weather_code": 3,
        "apparent_temperature": 11.6,
        "relative_humidity_2m": 62,
        "wind_speed_10m": 9.3,
    }
    return found


class FakeResponse(io.BytesIO):
    status = 200


class FakeForecast:
    """Stands in for ``urllib.request.urlopen``: records each request, then answers or raises
    with the first of ``replies`` while there are any, else with ``reply``."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, float | None]] = []
        self.sent: list[urllib.request.Request] = []
        self.reply: Any = answer()
        self.replies: list[Any] = []
        self.slept: list[float] = []

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append((request.full_url, timeout))
        self.sent.append(request)
        reply = self.replies.pop(0) if self.replies else self.reply
        if isinstance(reply, BaseException):
            raise reply
        body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        return FakeResponse(body)

    def query(self) -> dict[str, list[str]]:
        url = urlsplit(self.requests[-1][0])
        assert (url.scheme, url.netloc, url.path) == ("https", "api.open-meteo.com", "/v1/forecast")
        return parse_qs(url.query)


@pytest.fixture
def forecast(monkeypatch: pytest.MonkeyPatch) -> FakeForecast:
    fake = FakeForecast()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(time, "sleep", fake.slept.append)  # a retry never waits for real

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("weather-daily must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)


@pytest.fixture
def installed(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, no_model: None
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    for found in registry.discover(PLUGINS):
        registry.install(conn, found)
    return conn


def run(conn: sqlite3.Connection, trigger: dict[str, JsonValue] = REFRESH) -> JsonValue:
    result, published = runtime.run_plugin(
        conn, ID, trigger, {}, plugins_dir=PLUGINS, policy=Policy()
    )
    runtime.announce(published)
    return result


def card(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT slot, producer, json(a2ui_components) AS components, expires_at, updated_at"
        " FROM surfaces WHERE surface_id = ?",
        (SURFACE,),
    ).fetchone()
    if row is None:
        return None
    found = dict(row)
    found["components"] = json.loads(found["components"])
    return found


def glance_card(conn: sqlite3.Connection) -> dict[str, Any]:
    found = card(conn)
    assert found is not None
    (glance,) = [c for c in found["components"] if c["component"] == "GlanceCard"]
    return glance


def stat_card(conn: sqlite3.Connection) -> dict[str, Any]:
    found = card(conn)
    assert found is not None
    (stat,) = [c for c in found["components"] if c["component"] == "Stat"]
    return stat


def pieces(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """The published card's components by id, once the whole surface is valid for the catalog."""
    found = card(conn)
    assert found is not None
    components = found["components"]
    assert validation.validate_surface({"slot": "glance", "components": components}) == []
    return {c["id"]: c for c in components}


def shown(by_id: dict[str, dict[str, Any]], component_id: str) -> str:
    """What a component shows, as words: an icon as ``<name>``, a Range as ``[low-high]``, a Time
    as ``{style}``."""
    c = by_id[component_id]
    if "children" in c:
        return " ".join(shown(by_id, child) for child in c["children"])
    if c["component"] == "Range":
        return f"[{c['low']}-{c['high']}]"
    if c["component"] == "Time":
        return f"{{{c['style']}}}"
    return f"<{c['name']}>" if c["component"] == "Icon" else c["text"].replace("\u00a0", " ")


def day_rows(conn: sqlite3.Connection) -> list[list[str]]:
    """What each day's row shows, cell by cell."""
    by_id = pieces(conn)
    rows = by_id["days"]["children"]
    return [[shown(by_id, cell) for cell in by_id[row]["children"]] for row in rows]


def ranges(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [c for c in pieces(conn).values() if c["component"] == "Range"]


def timeless(caption: str) -> str:
    """The Stat's caption with the time its figures were read left out."""
    return re.sub(r" at \d{2}:\d{2}", " at <time>", caption)


def health(conn: sqlite3.Connection) -> health_mod.PluginHealth:
    return health_mod.plugin_health(conn, ID)


def runs(conn: sqlite3.Connection) -> list[RunRow]:
    return [RunRow.model_validate(dict(r)) for r in conn.execute("SELECT * FROM runs")]


# --- discovery of plugins/examples ---


def write(folder: Path, plugin_id: str) -> None:
    folder.mkdir(parents=True)
    doc = {"id": plugin_id, "name": plugin_id, "version": "1.0.0", "mode": "deterministic",
           "triggers": [{"type": "action", "id": "go"}], "capabilities": [],
           "entry": {"handler": "handler.py"}}  # fmt: skip
    (folder / "plugin.json").write_text(json.dumps(doc))


def test_discover_finds_top_level_then_example_plugins(tmp_path: Path) -> None:
    write(tmp_path / "zeta", "zeta")
    write(tmp_path / "examples" / "alpha", "alpha")
    (tmp_path / "examples" / ".cache").mkdir()  # hidden: not a plugin
    assert [m["id"] for m in registry.discover(tmp_path)] == ["zeta", "alpha"]
    assert registry.plugin_folder(tmp_path, "zeta") == tmp_path / "zeta"
    assert registry.plugin_folder(tmp_path, "alpha") == tmp_path / "examples" / "alpha"


def test_examples_alone_is_a_container_not_a_plugin(tmp_path: Path) -> None:
    (tmp_path / "examples").mkdir()  # no plugin.json: no error, nothing found
    assert registry.discover(tmp_path) == []
    write(tmp_path / "examples" / "only", "only")
    assert [m["id"] for m in registry.discover(tmp_path)] == ["only"]


def test_a_plugin_id_in_both_places_is_refused(tmp_path: Path) -> None:
    write(tmp_path / "twin", "twin")
    write(tmp_path / "examples" / "twin", "twin")
    with pytest.raises(ProblemError, match="twin") as err:
        registry.discover(tmp_path)
    assert [p.path for p in err.value.problems] == ["/twin/id"]


def test_an_invalid_example_stops_discovery_like_any_plugin(tmp_path: Path) -> None:
    (tmp_path / "examples" / "broken").mkdir(parents=True)
    (tmp_path / "examples" / "broken" / "plugin.json").write_text("{nope")
    with pytest.raises(ProblemError, match="broken"):
        registry.discover(tmp_path)


def test_the_repo_ships_weather_daily_as_a_valid_deterministic_plugin() -> None:
    ids = [m["id"] for m in registry.discover(PLUGINS)]
    assert ID in ids and len(ids) == len(set(ids))
    assert sorted(p.name for p in FOLDER.iterdir() if not p.name.startswith(("_", "."))) == [
        "handler.py",
        "plugin.json",
    ]  # no prompt.md: nothing here could ever be a model's task
    doc = json.loads((FOLDER / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert (doc["mode"], doc["capabilities"]) == ("deterministic", ["surfaces:glance"])
    vector = json.loads(
        (CORE / "schemas" / "vectors" / "plugin-manifest" / "valid" / f"{ID}.json").read_text()
    )
    # the core copies a manifest once its release is pinned (test_manifest_vectors_shipped)
    assert vector == doc or vector["version"] != doc["version"]


async def test_it_installs_disabled_and_is_listed(make_client: Any, no_model: None) -> None:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        listed = {p["id"]: p for p in (await client.get("/api/v1/plugins")).json()}
    assert listed[ID]["enabled"] is False and listed[ID]["actions"] == ["refresh"]


# --- the plugin ---


def test_cron_tick_fetches_today_and_publishes_one_glance_card(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    fire(ID, plugins_dir=PLUGINS)  # disabled: no call, no card
    assert forecast.requests == [] and card(installed) is None
    registry.enable(installed, ID, PLACE)
    fire(ID, plugins_dir=PLUGINS)
    (_, timeout), = forecast.requests  # fmt: skip
    assert timeout is not None and 0 < timeout <= 10
    # its own User-Agent: Cloudflare and many proxies refuse urllib's default with a 403 (#344)
    (request,) = forecast.sent
    assert request.get_header("User-agent") == f"GlueOS-{ID}/0.1.0"
    assert request.get_header("Accept") == "application/json"
    query = forecast.query()
    assert (query["latitude"], query["longitude"]) == (["40.42"], ["-3.7"])
    assert query["daily"] == [
        "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
        "wind_speed_10m_max"
    ]
    assert query["current"] == [
        "temperature_2m,weather_code,apparent_temperature,relative_humidity_2m,wind_speed_10m"
    ]
    assert query["hourly"] == ["temperature_2m,weather_code,precipitation_probability"]
    assert (query["timezone"], query["forecast_days"]) == (["auto"], ["4"])
    assert query["forecast_hours"] == ["12"]
    assert not {"temperature_unit", "wind_speed_unit", "apikey"} & query.keys()
    published = card(installed)
    assert published and (published["slot"], published["producer"]) == ("glance", f"plugin:{ID}")
    assert stat_card(installed) == {
        "id": "weather",
        "component": "Stat",
        "compact": "only",  # the orb's and the pill's reading: the card composes its own header
        "icon": "cloud-rain",
        "label": "Weather in Madrid",
        "value": "9° to 14°",  # no temperature now: the day's high alone would read as one
        "compactCaption": "60%",
        "caption": "Today 9° to 14°, 60% chance of rain. Light rain.",
        # an icon in the popover and the card's corner, not a button among actions (#426)
        "refresh": {"event": {"name": f"{ID}.refresh"}},
    }
    assert day_rows(installed) == [["Today", "<cloud-rain> 60%", "9°", "[9-14]", "14°"]]
    midnight = datetime.fromisoformat(today_utc()).replace(tzinfo=UTC) + timedelta(days=1)
    assert published["expires_at"] == midnight.isoformat(timespec="milliseconds")[:-6] + "Z"
    assert [(r.tier, r.trigger, r.status) for r in runs(installed)] == [("det", "cron", "ok")]
    assert health(installed).state == "ok"


def test_expiry_follows_the_places_own_midnight_and_units(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, {**PLACE, "place_name": " Denver ", "units": "imperial"})
    forecast.reply = {
        **four_days(precipitation_probability_max=[None, 80, 20, 19]),
        "utc_offset_seconds": -25200,
    }
    run(installed)
    query = forecast.query()
    assert (query["temperature_unit"], query["wind_speed_unit"]) == (["fahrenheit"], ["mph"])
    stat = stat_card(installed)
    assert (stat["label"], stat["value"], stat["compactCaption"]) == (
        "Weather in Denver",
        "12°",
        "6–14°",  # no estimate of rain
    )
    assert timeless(stat["caption"]) == (
        "Today 6° to 14°. Overcast at <time>, feels like 12°F, wind 9 mph."
    )
    by_id = pieces(installed)
    assert shown(by_id, "header") == (
        "Denver · updated {relative} 12° <cloud> Overcast 6° to 14° · feels like 12°"
    )
    published = card(installed)
    assert published and published["expires_at"].endswith("T07:00:00.000Z")  # midnight at UTC-7


def test_the_card_is_now_the_next_hours_and_a_row_per_day(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = {**four_days(), "hourly": next_hours()}
    run(installed)
    stat = stat_card(installed)
    by_id = pieces(installed)
    # the pill and the orb say what the card's header does: the temperature and the sky of now
    assert stat["value"] == by_id["now_figure"]["text"] == "12°"
    assert stat["icon"] == by_id["now_icon"]["name"] == "cloud"
    assert stat["compactCaption"] == "6–14° · 10%"
    assert timeless(stat["caption"]) == (
        "Today 6° to 14°, 10% chance of rain. Overcast at <time>, feels like 12°C, wind 9 km/h."
    )
    # the pill and the orb look for their Stat in reading order, not inside the summary
    assert by_id["root"]["children"] == ["weather", "details"]
    details = by_id["details"]
    assert (details["component"], details["open"]) == ("Disclosure", False)
    assert "label" not in details  # the clients' own Details and Less
    assert details["summary"] == "header"
    assert details["children"] == ["hours", "days_rule", "days"]
    assert by_id["header"]["children"] == ["where", "now"]
    # the clients lift the compact-only Stat's refresh to the card's corner and its menu
    assert stat["refresh"] == {"event": {"name": f"{ID}.refresh"}}
    assert not [c for c in by_id.values() if c["component"] == "Button" or "action" in c]
    # a narrow card breaks the quiet line between its parts, never inside one
    assert by_id["now_today"]["text"].split(" ") == [
        "6°\u00a0to\u00a014°\u00a0·", "10%\u00a0rain\u00a0·", "feels\u00a0like\u00a012°"
    ]  # fmt: skip
    assert by_id["now"]["children"] == ["now_figure", "now_words"]
    assert by_id["now_figure"]["variant"] == "display"
    # the sky of right now, not the day's
    assert shown(by_id, "header") == (
        "Madrid · updated {relative} 12° <cloud> Overcast 6° to 14° · 10% rain · feels like 12°"
    )
    assert day_rows(installed) == [
        ["Today", "<cloud-sun>", "6°", "[6-14]", "14°"],
        [weekday(1), "<cloud-rain> 80%", "7°", "[7-12]", "12°"],
        [weekday(2), "<cloud> 20%", "5°", "[5-11]", "11°"],
        [weekday(3), "<sun>", "3°", "[3-13]", "13°"],  # 19%: too little to say
    ]
    rows = [by_id[row] for row in by_id["days"]["children"]]
    assert by_id["days"]["layout"] == "table"
    assert [len(row["children"]) for row in rows] == [5] * 4  # a cell per column, rain or not
    weights = [[by_id[cell].get("weight") for cell in row["children"]] for row in rows]
    assert weights == [[None, None, None, 1, None]] * 4  # the Range takes the spare width
    assert {by_id[row["children"][3]]["component"] for row in rows} == {"Range"}
    assert [row["@accessibility"]["label"] for row in rows] == [
        "Today: Partly cloudy, 6° to 14°, now 12°",
        f"{weekday(1)}: Light rain, 7° to 12°, 80% chance of rain",
        f"{weekday(2)}: Overcast, 5° to 11°, 20% chance of rain",
        f"{weekday(3)}: Clear sky, 3° to 13°",
    ]
    tones = {c.get("tone") for c in by_id.values()}
    assert tones == {None, "muted"}  # rain is not time's amber


def test_the_card_says_when_the_forecast_was_read_as_an_instant(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = {**four_days(), "utc_offset_seconds": -25200}
    before = datetime.now(UTC).replace(microsecond=0)
    run(installed)
    by_id = pieces(installed)
    read = by_id["read"]
    assert (read["component"], read["style"]) == ("Time", "relative")
    at = datetime.fromisoformat(read["value"])
    assert at.utcoffset() == timedelta(0)
    assert before <= at <= datetime.now(UTC)
    assert shown(by_id, "where") == "Madrid · updated {relative}"
    assert not re.search(r"\d{2}:\d{2}", shown(by_id, "header"))


def test_a_wide_card_keeps_the_header_the_hours_and_the_days_in_one_readable_block(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = {**four_days(), "hourly": next_hours()}
    run(installed)
    by_id = pieces(installed)  # valid for the catalog
    assert by_id["root"]["maxWidth"] == "wide"
    assert by_id["root"]["children"] == ["weather", "details"]
    assert [c["id"] for c in by_id.values() if "maxWidth" in c] == ["root"]


def test_the_days_share_one_scale_and_todays_range_marks_now(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = four_days()
    run(installed)
    found = ranges(installed)
    assert [(r["min"], r["max"]) for r in found] == [(3, 14)] * 4
    assert [r.get("mark") for r in found] == [12, None, None, None]
    assert [r["@accessibility"]["label"] for r in found] == [
        "6° to 14°, now 12°", "7° to 12°", "5° to 11°", "3° to 13°"
    ]  # fmt: skip


@pytest.mark.parametrize(("now", "mark"), [(20.0, 14), (-5.0, 3), ("12", None), (None, None)])
def test_a_temperature_off_the_scale_is_marked_at_its_end_and_an_odd_one_is_not(
    installed: sqlite3.Connection, forecast: FakeForecast, now: object, mark: int | None
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = four_days()
    forecast.reply["current"]["temperature_2m"] = now
    run(installed)
    assert ranges(installed)[0].get("mark") == mark
    assert ("now_figure" in pieces(installed)) is (mark is not None)


def test_extreme_figures_keep_the_reading_short_and_the_card_valid(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = four_days(
        temperature_2m_max=[104.2, 12.1, 10.8, 13.0],
        temperature_2m_min=[-12.4, 7.4, 4.9, 3.1],
        precipitation_probability_max=[100, 80, 20, 19],
    )
    forecast.reply["current"]["temperature_2m"] = -12.4
    run(installed)
    stat = stat_card(installed)
    # 4 characters or fewer: more would make the orb a capsule
    assert (stat["value"], stat["compactCaption"]) == ("-12°", "-12–104° · 100%")
    assert day_rows(installed)[0] == ["Today", "<cloud-sun> 100%", "-12°", "[-12-104]", "104°"]


def test_no_temperature_now_and_no_rain_leaves_the_pill_the_days_figures_alone(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = answer(precipitation_probability_max=[None])
    run(installed)
    stat = stat_card(installed)
    assert stat["value"] == "9° to 14°" and "compactCaption" not in stat
    assert stat["caption"] == "Today 9° to 14°. Light rain."
    by_id = pieces(installed)
    assert shown(by_id, "now") == "<cloud-rain> Light rain 9° to 14°"


def test_a_day_with_one_temperature_still_has_a_scale(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = answer(temperature_2m_max=[9.4], temperature_2m_min=[8.6])
    run(installed)
    (only,) = ranges(installed)
    assert (only["low"], only["high"], only["min"], only["max"]) == (9, 9, 9, 10)


def hours(conn: sqlite3.Connection) -> list[str]:
    """What each hour of the strip shows; none when the card draws no strip."""
    by_id = pieces(conn)
    if "hours" not in by_id:  # nor a rule under the one the clients draw below the summary
        assert by_id["details"]["children"] == ["days"] and "days_rule" not in by_id
        return []
    assert by_id["hours"]["overflow"] == "scroll"
    return [shown(by_id, column) for column in by_id["hours"]["children"]]


def clock(hours: int) -> str:
    return hour_after(hours)[-5:]


def test_the_strip_starts_at_the_current_hour_and_says_rain_from_20_percent(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = {**four_days(), "hourly": next_hours()}
    run(installed)
    assert hours(installed) == [
        f"{clock(0)} <cloud-sun> 12°",
        f"{clock(1)} <cloud-rain> 13° 80%",
        f"{clock(2)} <cloud> 12° 20%",
        f"{clock(3)} <sun> 0°",
    ]
    by_id = pieces(installed)
    assert by_id["hours"]["@accessibility"] == {"label": "The next hours"}
    assert [by_id[c]["@accessibility"]["label"] for c in by_id["hours"]["children"][:2]] == [
        f"{clock(0)}: Partly cloudy, 12°",
        f"{clock(1)}: Light rain, 13°, 80% chance of rain",
    ]


def test_the_strip_leaves_out_past_hours_and_stops_at_twelve(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    hourly = {
        "time": [hour_after(n) for n in range(-3, 20)],
        "temperature_2m": [10.0] * 23,
        "weather_code": [0] * 23,
    }
    forecast.reply = {**four_days(), "hourly": hourly}
    run(installed)
    assert hours(installed) == [f"{clock(n)} <sun> 10°" for n in range(12)]


def test_the_current_hour_is_the_places_own(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    # a place 5:30 behind keeps its whole day ahead of UTC's midnight, whenever this runs
    local = datetime.now(UTC) - timedelta(hours=5, minutes=30)
    day = local.date()
    forecast.reply = {
        **four_days(time=[(day + timedelta(days=n)).isoformat() for n in range(4)]),
        "utc_offset_seconds": -19800,
        "hourly": next_hours(
            time=[(local + timedelta(hours=n)).strftime("%Y-%m-%dT%H:00") for n in range(-1, 3)]
        ),
    }
    run(installed)
    assert hours(installed)[0].startswith(f"{local:%H}:00 ")
    assert len(hours(installed)) == 3


@pytest.mark.parametrize(
    ("key", "odd"),
    [
        ("time", "2026-13-45T10:00"),
        ("time", "noon"),
        ("time", None),
        ("temperature_2m", "13"),
        ("temperature_2m", None),
        ("weather_code", True),
        ("weather_code", None),
    ],
)
def test_a_broken_hour_is_left_out_and_the_rest_are_drawn(
    installed: sqlite3.Connection, forecast: FakeForecast, key: str, odd: object
) -> None:
    registry.enable(installed, ID, PLACE)
    hourly = next_hours()
    hourly[key][1] = odd
    forecast.reply = {**four_days(), "hourly": hourly}
    run(installed)
    assert [said.split()[0] for said in hours(installed)] == [clock(0), clock(2), clock(3)]


@pytest.mark.parametrize("hourly", [None, [], {}, {"time": "now"}, {"time": [hour_after(0)]}])
def test_no_hours_means_no_strip(
    installed: sqlite3.Connection, forecast: FakeForecast, hourly: object
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = {**four_days(), "hourly": hourly}
    run(installed)
    assert hours(installed) == []


@pytest.mark.parametrize(
    "broken",
    [
        {"time": [day_after(0), "2026-13-45", day_after(2), day_after(3)]},
        {"time": [day_after(0), None, day_after(2), day_after(3)]},
        {"time": [day_after(0), day_after(0), day_after(2), day_after(3)]},
        {"weather_code": [2, "61", 3, 0]},
        {"temperature_2m_max": [14.4, None, 10.8, 13.0]},
        {"temperature_2m_min": [6.2, 1e9, 4.9, 3.1]},
        {"temperature_2m_min": [6.2, 12.9, 4.9, 3.1]},  # its low above its high
    ],
)
def test_a_broken_day_is_left_out_and_the_rest_are_drawn(
    installed: sqlite3.Connection, forecast: FakeForecast, broken: dict[str, Any]
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = four_days(**broken)
    run(installed)
    assert [row[0] for row in day_rows(installed)] == ["Today", weekday(2), weekday(3)]


@pytest.mark.parametrize(
    ("current", "caption"),
    [
        ({"apparent_temperature": "11", "wind_speed_10m": 9.3}, "Partly cloudy, wind 9 km/h"),
        ({"apparent_temperature": 11.6, "wind_speed_10m": True},
         "Partly cloudy, feels like 12°C"),
        ({"apparent_temperature": 900, "relative_humidity_2m": "x"}, "Partly cloudy"),
        ([], "Partly cloudy"),
        (None, "Partly cloudy"),
    ],
)  # fmt: skip
def test_an_odd_or_missing_extra_is_dropped(
    installed: sqlite3.Connection, forecast: FakeForecast, current: object, caption: str
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = {**four_days(precipitation_probability_max=[10]), "current": current}
    run(installed)
    stat = stat_card(installed)
    assert stat["caption"] == f"Today 6° to 14°, 10% chance of rain. {caption}."
    assert (stat["value"], stat["compactCaption"]) == ("6° to 14°", "10%")
    assert [row[1] for row in day_rows(installed)] == [
        "<cloud-sun>", "<cloud-rain>", "<cloud>", "<sun>"
    ]  # fmt: skip


async def test_refresh_button_publishes_and_sends_a_glance_delta(
    make_client: Any, forecast: FakeForecast, no_model: None
) -> None:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        await client.post(f"/api/v1/plugins/{ID}/enable", json={"config": PLACE})
        async with connect_ws(app, "/api/v1/stream?entity=surface") as ws:
            envelope = {"userAction": {"name": f"{ID}.refresh", "surfaceId": GLANCE_ID,
                                       "context": {}}}  # fmt: skip
            reply = await client.post("/api/v1/actions", json=envelope)
            delta = await ws.receive_json()
            while delta["id"] == "core-mascot":  # the run's start and end, from its thread, first
                delta = await ws.receive_json()
            # its own card's button refreshes it too
            envelope["userAction"]["surfaceId"] = SURFACE
            again = await client.post("/api/v1/actions", json=envelope)
        cards = (await client.get("/api/v1/surfaces?slot=glance")).json()
    assert reply.status_code == 200 and again.status_code == 200
    assert reply.json() == {
        "plugin_id": ID,
        "result": {"configured": True, "date": today_utc()},
        "queued": False,
    }
    assert (delta["op"], delta["id"], delta["data"]["slot"]) == ("upsert", SURFACE, "glance")
    assert [c["surface_id"] for c in cards].count(SURFACE) == 1
    assert len(forecast.requests) == 2


def test_no_place_means_no_network_call_and_a_card_that_says_where_to_set_it(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    enable_unchecked(installed, ID, {})  # saved before the manifest required a place
    assert run(installed) == {"configured": False}
    assert forecast.requests == []
    glance = glance_card(installed)
    assert glance["title"] == "Choose a place for the weather"
    assert "Settings" in glance["body"]
    assert health(installed).state == "ok"


@pytest.mark.parametrize(
    "config",
    [
        {"place_name": "Madrid"},  # half set
        {**PLACE, "latitude": "40.4"},
        {**PLACE, "latitude": 91},
        {**PLACE, "longitude": True},
        {**PLACE, "place_name": "   "},
        {**PLACE, "units": "kelvin"},
    ],
)
def test_a_bad_config_fails_plainly_without_a_network_call(
    installed: sqlite3.Connection, forecast: FakeForecast, config: dict[str, Any]
) -> None:
    enable_unchecked(installed, ID, config)  # enable refuses it; a manifest change does not
    with pytest.raises(ValueError, match="config"):
        run(installed)
    assert forecast.requests == [] and card(installed) is None
    assert health(installed).state == "failed"


FAILURES: list[Any] = [
    TimeoutError("timed out"),
    urllib.error.HTTPError(
        "https://api.open-meteo.com", 500, "Server Error", email.message.Message(), None
    ),
    urllib.error.URLError("no route"),
    b"<html>not json</html>",
    b"[1, 2]",
    answer(temperature_2m_max=["14"]),  # a string where a number belongs
    answer(temperature_2m_min=[20.0]),  # above the high
    answer(weather_code=[True]),
    answer(time=["yesterday"]),
    answer(precipitation_probability_max=[float("nan")]),
    {"daily": answer()["daily"]},  # no utc_offset_seconds
    answer(time=["2001-01-01"]),  # a day that is over: never published as today's
    answer(weather_code=[]),
]


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failing_source_degrades_health_and_publishes_no_fresh_card(
    installed: sqlite3.Connection, forecast: FakeForecast, failure: Any
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = failure
    with pytest.raises(Exception):  # noqa: B017 - any failure, as long as it is recorded
        run(installed, CRON)
    assert card(installed) is None
    state = health(installed)
    assert state.state == "failed" and state.since is not None
    (recorded,) = runs(installed)
    assert recorded.tier == "det" and recorded.status in ("error", "timeout")


STEP = "Open-Meteo forecast request (GET /v1/forecast)"


def http_error(code: int, body: bytes = b"") -> urllib.error.HTTPError:
    url = "https://api.open-meteo.com/v1/forecast"
    return urllib.error.HTTPError(url, code, "Error", email.message.Message(), io.BytesIO(body))


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (http_error(403, b"<html><title>Attention Required! | Cloudflare</title></html>"),
         f"{STEP} answered HTTP 403"),
        (http_error(400, b'{"error": true, "reason": "Latitude must be in range"}'),
         f"{STEP} answered HTTP 400: Latitude must be in range"),
        (TimeoutError("timed out"), f"{STEP} failed: TimeoutError"),
        (urllib.error.URLError(ConnectionRefusedError("refused")),
         f"{STEP} failed: ConnectionRefusedError"),
        (b"<html>not json</html>", f"{STEP} answer is not JSON"),
        (b"[1, 2]", f"{STEP} answer is not a JSON object"),
    ],
)  # fmt: skip
def test_a_failure_names_the_step_that_failed(
    installed: sqlite3.Connection, forecast: FakeForecast, failure: Any, said: str
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = failure
    with pytest.raises(Exception) as raised:  # noqa: B017 - the wording is what is checked
        run(installed)
    assert str(raised.value) == said
    row = installed.execute(
        "SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)
    ).fetchone()
    assert said in row["last_error"]
    assert "html" not in row["last_error"].lower()
    assert [r.status for r in runs(installed)] == ["error"]


def test_a_passing_503_is_tried_again_and_the_forecast_shows(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.replies = [http_error(503)]
    run(installed, CRON)
    assert len(forecast.requests) == 2 and forecast.slept == [0.5]
    assert card(installed) is not None and health(installed).state == "ok"


def test_a_network_error_is_tried_again_and_a_retry_after_is_waited(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    busy = http_error(429)
    busy.headers["Retry-After"] = "2"
    forecast.replies = [urllib.error.URLError(ConnectionResetError("reset")), busy]
    run(installed, CRON)
    assert len(forecast.requests) == 3 and forecast.slept == [0.5, 2.0]
    assert health(installed).state == "ok"


def test_three_503s_fail_as_one_did(installed: sqlite3.Connection, forecast: FakeForecast) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.replies = [http_error(503), http_error(503)]
    forecast.reply = http_error(503, b'{"error": true, "reason": "Too busy"}')
    with pytest.raises(RuntimeError) as raised:
        run(installed, CRON)
    assert str(raised.value) == f"{STEP} answered HTTP 503: Too busy"
    assert len(forecast.requests) == 3 and forecast.slept == [0.5, 1.5]
    assert card(installed) is None and health(installed).state == "failed"


def test_a_refusal_is_not_tried_again(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    forecast.reply = http_error(400, b'{"error": true, "reason": "Latitude must be in range"}')
    with pytest.raises(RuntimeError, match="HTTP 400"):
        run(installed, CRON)
    assert len(forecast.requests) == 1 and forecast.slept == []


def test_recovery_clears_the_degraded_state(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    run(installed)
    before = card(installed)
    forecast.reply = TimeoutError("timed out")
    with pytest.raises(RuntimeError, match="failed: TimeoutError"):
        run(installed)
    assert health(installed).state == "failed"
    assert card(installed) == before  # the earlier card is untouched, and still expires tonight
    forecast.reply = answer(weather_code=[0], precipitation_probability_max=[0])
    run(installed)
    assert health(installed).state == "ok"
    row = installed.execute(
        "SELECT last_error, degraded_since FROM source_health WHERE plugin_id = ?", (ID,)
    ).fetchone()
    assert tuple(row) == (None, None)
    stat = stat_card(installed)
    assert stat["icon"] == "sun" and stat["caption"].endswith("Clear sky.")


def test_every_run_is_deterministic_with_no_model_call(
    installed: sqlite3.Connection, forecast: FakeForecast
) -> None:
    registry.enable(installed, ID, PLACE)
    run(installed, CRON)
    run(installed, REFRESH)
    forecast.reply = TimeoutError("timed out")
    with pytest.raises(RuntimeError, match="failed: TimeoutError"):
        run(installed, CRON)
    assert {r.tier for r in runs(installed)} == {"det"}  # never s1 (reflex) or s2 (harness)
    source = (FOLDER / "handler.py").read_text()
    assert "glueos" not in source  # talks to the core only through ctx
