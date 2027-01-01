"""The weather for one place on the glance, from Open-Meteo (free, no key): now, the next hours and
the next days. No model calls.

The settings page finds the place by name (``options`` of ``place_name``, PST.12) with Open-Meteo's
own place search, also keyless (``GET https://geocoding-api.open-meteo.com/v1/search``): each
choice is the place's name and fills ``latitude`` and ``longitude``. A place typed by hand, with
its coordinates, works as before.

The reference deterministic plugin: read and check the config, do the outbound I/O with a timeout,
check every field of the untrusted answer, and publish only once all of that worked. Any failure
raises, so the runtime records it in ``source_health`` (degraded) and publishes nothing; the last
good card stays only until the end of its own day (``expires_at``), never into the next one.
"""

import json
import math
import re
import time as clock
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, time, timedelta

API = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_SECONDS = 5
# Open-Meteo answers a passing 503 now and then (2026-12-26): two more tries before failing
RETRY_DELAYS = (0.5, 1.5)
RETRY_STATUSES = (429, 500, 502, 503, 504)
MAX_RETRY_AFTER = 3.0  # seconds; a longer Retry-After is waited out by the next cron tick instead
# its own User-Agent: Cloudflare and many proxies refuse urllib's default with a 403 (issue #344)
USER_AGENT = "GlueOS-weather-daily/0.1.0"
STEP = "Open-Meteo forecast request (GET /v1/forecast)"
PLACES_API = "https://geocoding-api.open-meteo.com/v1/search"
PLACES_SHOWN = 10
MAX_ERROR_BODY = 4096
MAX_BODY = 64 * 1024  # the hours' and the days' figures are well under 8 KB
SURFACE_ID = "plugin:weather-daily:today"
FORECAST_DAYS = 4  # today and the next three
FORECAST_HOURS = 12  # from the current one
RAIN_WORTH_SAYING = 20  # percent; an hour or a day under it shows no chance of rain
FIELDS = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_probability_max",
    "wind_speed_10m_max",
)
HOURLY_FIELDS = ("temperature_2m", "weather_code", "precipitation_probability")
CURRENT_FIELDS = (
    "temperature_2m",
    "weather_code",
    "apparent_temperature",
    "relative_humidity_2m",
    "wind_speed_10m",
)

# WMO weather interpretation codes, as Open-Meteo documents them. Only this table reaches the card.
CONDITIONS = {
    0: "Clear sky",
    1: "Mostly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Freezing fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    56: "Light freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Light snow showers",
    86: "Snow showers",
    95: "Thunderstorms",
    96: "Thunderstorms with hail",
    99: "Thunderstorms with heavy hail",
}
UNSET_CARD = [
    {"id": "root", "component": "Column", "children": ["weather"]},
    {
        "id": "weather",
        "component": "GlanceCard",
        "title": "Choose a place for the weather",
        "body": "Add a place in Settings, under Plugins, to see today's forecast here.",
    },
]


class PlaceSearchFailed(Exception):
    """The place search did not answer: words for the owner on the settings page."""

    for_owner = True


def handle(ctx, trigger, payload):
    if trigger["type"] == "options":
        return {"options": places(payload.get("query") or ""), "more": False}
    place = read_place(ctx.config)
    if place is None:  # not set up yet: no network call, one quiet card that says what to do
        ctx.publish_surface("glance", UNSET_CARD, surface_id=SURFACE_ID)
        return {"configured": False}
    forecast = parse(fetch(place), ctx.at)
    ctx.publish_surface(
        "glance", card(place, forecast), surface_id=SURFACE_ID, expires_at=forecast["expires_at"]
    )
    return {"configured": True, "date": forecast["date"]}


def places(query):
    """The places whose name starts like ``query``, most populated first, as choices of
    ``place_name``: its name, the name with its region and country, and its coordinates as
    ``sets``. No words typed, no call."""
    words = " ".join(query.split())[:80]
    if not words:
        return []
    asked = {"name": words, "count": PLACES_SHOWN, "language": "en", "format": "json"}
    request = urllib.request.Request(
        f"{PLACES_API}?{urllib.parse.urlencode(asked)}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        data = json.loads(read(request))
    except (urllib.error.URLError, OSError, RuntimeError, ValueError):
        raise PlaceSearchFailed("The place search did not answer: try again in a while, or type"
                                " the latitude and longitude") from None  # fmt: skip
    rows = data.get("results") if isinstance(data, dict) else None
    found = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        name = " ".join(row["name"].split())[:80]
        try:
            latitude = _number(row.get("latitude"), 90, "latitude")
            longitude = _number(row.get("longitude"), 180, "longitude")
        except ValueError:
            continue
        around = [row.get(k) for k in ("admin1", "country")]
        label = ", ".join(dict.fromkeys(t.strip() for t in [name, *around]
                                        if isinstance(t, str) and t.strip()))  # fmt: skip
        if name:
            found.append({"value": name, "label": label[:120],
                          "sets": {"latitude": round(latitude, 4),
                                   "longitude": round(longitude, 4)}})  # fmt: skip
    return found


def read_place(config):
    """The checked place, ``None`` when none is set; a half-set or wrong config raises (enable
    checks ``config_schema``, but a config saved before the manifest changed is not rechecked)."""
    keys = ("place_name", "latitude", "longitude")
    if not any(config.get(k) not in (None, "") for k in keys):
        return None
    name = config.get("place_name")
    if not isinstance(name, str) or not 0 < len(name.strip()) <= 80:
        raise ValueError("config place_name must be text of 1 to 80 characters")
    units = config.get("units", "metric")
    if units not in ("metric", "imperial"):
        raise ValueError("config units must be 'metric' or 'imperial'")
    return {
        "name": name.strip(),
        "latitude": _number(config.get("latitude"), 90, "config latitude"),
        "longitude": _number(config.get("longitude"), 180, "config longitude"),
        "units": units,
    }


def fetch(place):
    """Open-Meteo's answer for ``place``; raises, naming the step, on a timeout, an HTTP
    error or a body that is not a JSON object. A 429, a 5xx or a network error is tried twice more
    first (:data:`RETRY_DELAYS`)."""
    query = {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "daily": ",".join(FIELDS),
        "hourly": ",".join(HOURLY_FIELDS),
        "current": ",".join(CURRENT_FIELDS),
        "timezone": "auto",  # "today" and the card's expiry follow the place's own clock
        "forecast_days": FORECAST_DAYS,
        "forecast_hours": FORECAST_HOURS,
    }
    if place["units"] == "imperial":
        query["temperature_unit"] = "fahrenheit"
        query["wind_speed_unit"] = "mph"
    request = urllib.request.Request(
        f"{API}?{urllib.parse.urlencode(query)}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    for delay in (*RETRY_DELAYS, None):
        try:
            body = read(request)
            break
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_STATUSES or delay is None:
                raise RuntimeError(refusal(error)) from None
            delay = retry_after(error.headers, delay)
        except (urllib.error.URLError, OSError) as error:  # timeouts, DNS, refused connections
            reason = getattr(error, "reason", None) or error
            if delay is None:
                raise RuntimeError(f"{STEP} failed: {type(reason).__name__}") from None
        clock.sleep(delay)
    if len(body) > MAX_BODY:
        raise ValueError(f"{STEP} answer is too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError(f"{STEP} answer is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError(f"{STEP} answer is not a JSON object")
    return data


def read(request):
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise RuntimeError(f"{STEP} answered HTTP {response.status}")
        return response.read(MAX_BODY + 1)


def retry_after(headers, delay):
    """The seconds a ``Retry-After`` asks for, kept between ``delay`` and :data:`MAX_RETRY_AFTER`;
    ``delay`` when there is none or it is a date."""
    try:
        asked = float((headers or {}).get("Retry-After") or "")
    except ValueError:
        return delay
    return min(max(asked, delay), MAX_RETRY_AFTER)


def refusal(error):
    """What an HTTP error says: the step, the status and Open-Meteo's own ``reason`` when the body
    is its JSON error (``{"error": true, "reason": ...}``); never the rest of the body."""
    said = f"{STEP} answered HTTP {error.code}"
    try:
        found = json.loads(error.read(MAX_ERROR_BODY + 1)[:MAX_ERROR_BODY])
    except Exception:  # noqa: BLE001 - no body, a cut-off one or HTML: not Open-Meteo's answer
        found = None
    reason = found.get("reason") if isinstance(found, dict) else None
    if isinstance(reason, str) and reason.strip():
        return f"{said}: {reason.strip()[:200]}"
    return said


def parse(data, now):
    """Today's checked values, when they go stale, the next hours and the next days; raises on any
    missing or odd field of today's."""
    daily = data.get("daily")
    if not isinstance(daily, dict):
        raise ValueError("forecast answer has no daily section")

    def first(key):
        values = daily.get(key)
        if not isinstance(values, list) or not values:
            raise ValueError(f"forecast answer has no {key}")
        return values[0]

    day_text = first("time")
    if not isinstance(day_text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_text):
        raise ValueError("forecast date is not YYYY-MM-DD")
    day = date.fromisoformat(day_text)
    offset = data.get("utc_offset_seconds")
    if isinstance(offset, bool) or not isinstance(offset, int) or abs(offset) > 18 * 3600:
        raise ValueError("forecast utc_offset_seconds is not a whole number of seconds")
    # midnight after that day, on the place's clock, in UTC
    ends = datetime.combine(day + timedelta(days=1), time(), UTC) - timedelta(seconds=offset)
    if ends <= now:
        raise ValueError("forecast is for a day that is already over")
    code = first("weather_code")
    if isinstance(code, bool) or not isinstance(code, int):
        raise ValueError("forecast weather_code is not a whole number")
    high = round(_number(first("temperature_2m_max"), 150, "forecast high"))
    low = round(_number(first("temperature_2m_min"), 150, "forecast low"))
    if low > high:
        raise ValueError("forecast low is above its high")
    rain = first("precipitation_probability_max")  # may be null where there is no estimate
    # extras: absent is fine, odd is dropped
    current = data.get("current") if isinstance(data.get("current"), dict) else {}
    temperature = current.get("temperature_2m")
    sky = current.get("weather_code")
    if isinstance(sky, bool) or not isinstance(sky, int) or sky not in CONDITIONS:
        sky = code
    feels = current.get("apparent_temperature")
    wind = current.get("wind_speed_10m")
    humidity = current.get("relative_humidity_2m")
    return {
        "date": day.isoformat(),
        "expires_at": ends.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "condition": CONDITIONS.get(code, "Today's forecast"),
        "icon": icon_for(code),
        "high": high,
        "low": low,
        "rain": None if rain is None else round(_number(rain, 100, "forecast rain chance")),
        "read": now.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "read_at": f"{now + timedelta(seconds=offset):%H:%M}",
        "now": round(temperature) if _in_range(temperature, 150) else None,
        "now_condition": CONDITIONS.get(sky, "Today's forecast"),
        "now_icon": icon_for(sky),
        "feels": round(feels) if _in_range(feels, 150) else None,
        "wind": round(wind) if _in_range(wind, 500) else None,
        "humidity": round(humidity) if _in_range(humidity, 100) else None,
        "hours": hours_ahead(data.get("hourly"), now + timedelta(seconds=offset)),
        "days": days_ahead(daily, day),
    }


def icon_for(code):
    """Map a WMO weather code to a closed catalog Icon token."""
    if code == 0:
        return "sun"
    if code in (1, 2):
        return "cloud-sun"
    if code == 3:
        return "cloud"
    if code in (45, 48):
        return "fog"
    if code in (71, 73, 75, 77, 85, 86):
        return "cloud-snow"
    if code in (95, 96, 99):
        return "cloud-lightning"
    if 51 <= code <= 67 or 80 <= code <= 82:
        return "cloud-rain"
    return "cloud-sun"


def hours_ahead(hourly, local_now):
    """The hours the answer holds from the current one on the place's clock, at most
    :data:`FORECAST_HOURS`; one whose time, temperature or condition is missing or odd is left
    out."""
    times = hourly.get("time") if isinstance(hourly, dict) else None
    if not isinstance(times, list):
        return []
    current = local_now.replace(tzinfo=None, minute=0, second=0, microsecond=0)
    hours = []
    for index, said in enumerate(times):
        if not isinstance(said, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", said):
            continue
        try:
            at = datetime.fromisoformat(said)
        except ValueError:
            continue
        code, temperature, rain = (_ith(hourly, key, index) for key in (
            "weather_code", "temperature_2m", "precipitation_probability"))  # fmt: skip
        if at < current or not _in_range(temperature, 150):
            continue
        if isinstance(code, bool) or not isinstance(code, int):
            continue
        hours.append({
            "hour": f"{at:%H:%M}",
            "condition": CONDITIONS.get(code, "Forecast"),
            "icon": icon_for(code),
            "temperature": round(temperature),
            "rain": round(rain) if _in_range(rain, 100) else None,
        })  # fmt: skip
    return hours[:FORECAST_HOURS]


def days_ahead(daily, today):
    """The days after today that the answer holds (at most :data:`FORECAST_DAYS` - 1), each with
    its weekday, figures and condition; a day whose fields are missing or odd is left out, since
    only today's forecast is required to draw the card."""
    times = daily.get("time")
    if not isinstance(times, list):
        return []
    days = []
    for index in range(1, min(len(times), FORECAST_DAYS)):
        try:
            day = date.fromisoformat(times[index])
        except (TypeError, ValueError):
            continue
        if day <= today:
            continue
        code, high, low = (_ith(daily, key, index) for key in (
            "weather_code", "temperature_2m_max", "temperature_2m_min"))  # fmt: skip
        if isinstance(code, bool) or not isinstance(code, int):
            continue
        if not (_in_range(high, 150) and _in_range(low, 150)) or low > high:
            continue
        rain = _ith(daily, "precipitation_probability_max", index)
        wind = _ith(daily, "wind_speed_10m_max", index)
        days.append({
            "weekday": day.strftime("%a"),
            "condition": CONDITIONS.get(code, "Forecast"),
            "icon": icon_for(code),
            "high": round(high),
            "low": round(low),
            "rain": round(max(min(rain, 100), 0)) if _in_range(rain, 100) else None,
            "wind": round(wind) if _in_range(wind, 500) else None,
        })  # fmt: skip
    return days


def _ith(series, key, index):
    """The ``index``-th value of a daily or hourly series, ``None`` when it is not there."""
    values = series.get(key)
    return values[index] if isinstance(values, list) and len(values) > index else None


def _in_range(value, limit):
    """True for a finite number within ``-limit..limit``, never a bool."""
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(value)
        and abs(value) <= limit
    )


def card(place, forecast):
    """The orb's and the pill's reading as a Stat only they draw, whose refresh is the card's too,
    and the card: the place and the weather now, which open the next hours and a table with a row
    per day."""
    speed = "mph" if place["units"] == "imperial" else "km/h"
    hours = [hour_column(f"hour{index}", hour) for index, hour in enumerate(forecast["hours"])]
    days = [{**forecast, "weekday": "Today"}, *forecast["days"]]
    least = min(day["low"] for day in days)
    most = max(*(day["high"] for day in days), least + 1)  # a Range needs a scale with some length
    rows = [day_row(f"day{index}", day, least, most) for index, day in enumerate(days)]
    strip = ["hours", "days_rule"] if hours else []
    return [
        {
            "id": "root",
            "component": "Column",
            "maxWidth": "wide",
            "gap": "medium",
            "align": "stretch",
            "children": ["weather", "details"],
        },
        reading(place, forecast, speed),
        {
            "id": "details",
            "component": "Disclosure",
            "summary": "header",
            "children": [*strip, "days"],
            "open": False,
        },
        *now_header(place, forecast),
        *([
            {
                "id": "hours",
                "component": "Row",
                "overflow": "scroll",
                "align": "start",
                "gap": "medium",
                "children": [hour[0]["id"] for hour in hours],
                "@accessibility": {"label": "The next hours"},
            },
            {"id": "days_rule", "component": "Divider"},
        ] if hours else []),
        *(component for hour in hours for component in hour),
        {
            "id": "days",
            "component": "Column",
            "layout": "table",
            "gap": "medium",
            "children": [row[0]["id"] for row in rows],
        },
        *(component for row in rows for component in row),
    ]  # fmt: skip


def reading(place, forecast, speed):
    """The Stat of the orb and the pill: the temperature now, as the card's header, then the day's
    low to high and chance of rain. With no temperature now, the low to high is the value: a high
    in its place would read as now."""
    unit = "°F" if place["units"] == "imperial" else "°C"
    reach = f"{forecast['low']}° to {forecast['high']}°"
    rain = None if forecast["rain"] is None else f"{max(forecast['rain'], 0)}%"
    short = f"{forecast['low']}–{forecast['high']}°"  # a pill on a phone has room for little more
    right_now, said = [forecast["now_condition"]], [short, *([rain] if rain else [])]
    if forecast["now"] is None:
        said.pop(0)
        value = reach
    else:
        value = f"{forecast['now']}°"
        right_now[0] += f" at {forecast['read_at']}"
    if forecast["feels"] is not None:
        right_now.append(f"feels like {forecast['feels']}{unit}")
    if forecast["wind"] is not None:
        right_now.append(f"wind {forecast['wind']} {speed}")
    today = f"Today {reach}" + (f", {rain} chance of rain" if rain else "")
    return {
        "id": "weather",
        "component": "Stat",
        "compact": "only",
        "icon": forecast["now_icon"],
        "label": f"Weather in {place['name']}",
        "value": value,
        **({"compactCaption": " · ".join(said)} if said else {}),
        "caption": f"{today}. {', '.join(right_now)}.",
        "refresh": {"event": {"name": "weather-daily.refresh"}},
    }


def now_header(place, forecast):
    """The place and how long ago it was read; under it the temperature now, large, and beside it
    the condition over the day's low to high, its chance of rain and how it feels."""
    figure = [] if forecast["now"] is None else ["now_figure"]
    today = [f"{forecast['low']}° to {forecast['high']}°"]
    if forecast["rain"] is not None:
        today.append(f"{max(forecast['rain'], 0)}% rain")
    if forecast["feels"] is not None:
        today.append(f"feels like {forecast['feels']}°")
    # a narrow card breaks the line between its parts, never inside one
    today = "\u00a0· ".join(part.replace(" ", "\u00a0") for part in today)
    side = "end" if figure else "start"
    return [
        {"id": "header", "component": "Column", "gap": "tight", "align": "stretch",
         "children": ["where", "now"]},
        {"id": "where", "component": "Row", "gap": "tight", "children": ["place", "read"]},
        {"id": "place", "component": "Text", "variant": "caption",
         "text": f"{place['name']} · updated"},
        {"id": "read", "component": "Time", "style": "relative", "value": forecast["read"]},
        {"id": "now", "component": "Row", "align": "end", "children": [*figure, "now_words"]},
        *([{"id": "now_figure", "component": "Text", "variant": "display",
            "text": f"{forecast['now']}°"}] if figure else []),
        {"id": "now_words", "component": "Column", "weight": 1, "gap": "tight", "align": side,
         "children": ["now_sky", "now_today"]},
        {"id": "now_sky", "component": "Row", "align": "center", "gap": "small", "justify": side,
         "children": ["now_icon", "now_condition"]},
        {"id": "now_icon", "component": "Icon", "name": forecast["now_icon"]},
        {"id": "now_condition", "component": "Text", "variant": "title",
         "text": forecast["now_condition"]},
        {"id": "now_today", "component": "Text", "variant": "caption", "text": today},
    ]  # fmt: skip


def hour_column(column, hour):
    """One hour of the strip, its Column first; the chance of rain stands last, so the
    temperatures of all the hours share a line."""
    rainy = worth_saying(hour["rain"])
    words = f"{hour['hour']}: {hour['condition']}, {hour['temperature']}°"
    return [
        {
            "id": column,
            "component": "Column",
            "align": "center",
            "gap": "tight",
            "children": [f"{column}_time", f"{column}_icon", f"{column}_figure",
                         *([f"{column}_rain"] if rainy else [])],
            "@accessibility": {"label": words + spoken_rain(hour["rain"])},
        },
        {"id": f"{column}_time", "component": "Text", "variant": "caption", "text": hour["hour"]},
        {"id": f"{column}_icon", "component": "Icon", "name": hour["icon"]},
        {"id": f"{column}_figure", "component": "Text", "text": f"{hour['temperature']}°"},
        *([{"id": f"{column}_rain", "component": "Text", "variant": "caption",
            "text": f"{hour['rain']}%"}] if rainy else []),
    ]  # fmt: skip


def day_row(row, day, least, most):
    """One day's line, its Row first: its low to high on the scale ``least`` to ``most`` that every
    day shares, today's marked at the temperature now. The Range alone has a weight, so its track
    takes the room the other columns of the table leave."""
    rainy = worth_saying(day["rain"])
    reach = f"{day['low']}° to {day['high']}°"
    bar = {"id": f"{row}_range", "component": "Range", "weight": 1, "low": day["low"],
           "high": day["high"], "min": least, "max": most}  # fmt: skip
    if day.get("now") is not None:
        bar["mark"] = min(max(day["now"], least), most)  # one off the scale stands at its end
        reach += f", now {day['now']}°"
    bar["@accessibility"] = {"label": reach}
    cells = [
        {"id": f"{row}_name", "component": "Text", "text": day["weekday"]},
        {
            "id": f"{row}_sky",
            "component": "Row",
            "justify": "start",
            "gap": "tight",
            "children": [f"{row}_icon", *([f"{row}_rain"] if rainy else [])],
        },
        {"id": f"{row}_low", "component": "Row", "justify": "end",
         "children": [f"{row}_low_text"]},
        bar,
        {"id": f"{row}_high", "component": "Row", "justify": "end",
         "children": [f"{row}_high_text"]},
    ]  # fmt: skip
    return [
        {
            "id": row,
            "component": "Row",
            "align": "center",
            "gap": "small",
            "children": [cell["id"] for cell in cells],
            "@accessibility": {
                "label": f"{day['weekday']}: {day['condition']}, {reach}{spoken_rain(day['rain'])}"
            },
        },
        *cells,
        {"id": f"{row}_icon", "component": "Icon", "name": day["icon"]},
        *([{"id": f"{row}_rain", "component": "Text", "variant": "caption",
            "text": f"{day['rain']}%"}] if rainy else []),
        {"id": f"{row}_low_text", "component": "Text", "tone": "muted", "text": f"{day['low']}°"},
        {"id": f"{row}_high_text", "component": "Text", "text": f"{day['high']}°"},
    ]  # fmt: skip


def worth_saying(rain):
    return rain is not None and rain >= RAIN_WORTH_SAYING


def spoken_rain(rain):
    """The end of an hour's or a day's label, which stands in for its cells when read aloud."""
    return f", {rain}% chance of rain" if worth_saying(rain) else ""


def _number(value, limit, what):
    """``value`` if it is a finite number within ``-limit..limit``, else raise."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{what} is not a number")
    if abs(value) > limit:
        raise ValueError(f"{what} is out of range")
    return value
