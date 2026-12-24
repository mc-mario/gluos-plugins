"""Today's forecast and the next days for one place on the glance, from Open-Meteo (free, no
key). No model calls.

The reference deterministic plugin: read and check the config, do the outbound I/O with a timeout,
check every field of the untrusted answer, and publish only once all of that worked. Any failure
raises, so the runtime records it in ``source_health`` (degraded) and publishes nothing; the last
good card stays only until the end of its own day (``expires_at``), never into the next one.
"""

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, time, timedelta

API = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_SECONDS = 5
# its own User-Agent: Cloudflare and many proxies refuse urllib's default with a 403 (issue #344)
USER_AGENT = "GlueOS-weather-daily/0.1.0"
STEP = "Open-Meteo forecast request (GET /v1/forecast)"
MAX_ERROR_BODY = 4096
MAX_BODY = 64 * 1024  # today's and the next three days' figures are well under 8 KB
SURFACE_ID = "plugin:weather-daily:today"
FORECAST_DAYS = 4  # today and the next three
RAIN_WORTH_SAYING = 20  # percent; a day under it shows no chance of rain
FIELDS = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_probability_max",
    "wind_speed_10m_max",
)
CURRENT_FIELDS = (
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


def handle(ctx, trigger, payload):
    place = read_place(ctx.config)
    if place is None:  # not set up yet: no network call, one quiet card that says what to do
        ctx.publish_surface("glance", UNSET_CARD, surface_id=SURFACE_ID)
        return {"configured": False}
    forecast = parse(fetch(place), ctx.at)
    ctx.publish_surface(
        "glance", card(place, forecast), surface_id=SURFACE_ID, expires_at=forecast["expires_at"]
    )
    return {"configured": True, "date": forecast["date"]}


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
    """Open-Meteo's answer for today at ``place``; raises, naming the step, on a timeout, an HTTP
    error or a body that is not a JSON object."""
    query = {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "daily": ",".join(FIELDS),
        "current": ",".join(CURRENT_FIELDS),
        "timezone": "auto",  # "today" and the card's expiry follow the place's own clock
        "forecast_days": FORECAST_DAYS,
    }
    if place["units"] == "imperial":
        query["temperature_unit"] = "fahrenheit"
        query["wind_speed_unit"] = "mph"
    request = urllib.request.Request(
        f"{API}?{urllib.parse.urlencode(query)}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise RuntimeError(f"{STEP} answered HTTP {response.status}")
            body = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as error:
        raise RuntimeError(refusal(error)) from None
    except (urllib.error.URLError, OSError) as error:  # timeouts, DNS, refused connections
        reason = getattr(error, "reason", None) or error
        raise RuntimeError(f"{STEP} failed: {type(reason).__name__}") from None
    if len(body) > MAX_BODY:
        raise ValueError(f"{STEP} answer is too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError(f"{STEP} answer is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError(f"{STEP} answer is not a JSON object")
    return data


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
    """Today's checked values, when they go stale and the next days; raises on any missing or odd
    field of today's."""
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
    rain = first("precipitation_probability_max")  # may be null where there is no estimate
    # extras: absent is fine, odd is dropped
    current = data.get("current") if isinstance(data.get("current"), dict) else {}
    feels = current.get("apparent_temperature")
    wind = current.get("wind_speed_10m")
    humidity = current.get("relative_humidity_2m")
    return {
        "date": day.isoformat(),
        "expires_at": ends.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "condition": CONDITIONS.get(code, "Today's forecast"),
        "icon": icon_for(code),
        "high": round(_number(first("temperature_2m_max"), 150, "forecast high")),
        "low": round(_number(first("temperature_2m_min"), 150, "forecast low")),
        "rain": None if rain is None else round(_number(rain, 100, "forecast rain chance")),
        "feels": round(feels) if _in_range(feels, 150) else None,
        "wind": round(wind) if _in_range(wind, 500) else None,
        "humidity": round(humidity) if _in_range(humidity, 100) else None,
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
        if not (_in_range(high, 150) and _in_range(low, 150)):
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


def _ith(daily, key, index):
    """The ``index``-th value of a daily series, ``None`` when it is not there."""
    values = daily.get(key)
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
    """The reading as a Stat, all that an orb or a pill has room for, and under it a row per day."""
    unit = "°F" if place["units"] == "imperial" else "°C"
    speed = "mph" if place["units"] == "imperial" else "km/h"
    right_now = []
    if forecast["feels"] is not None:
        right_now.append(f"feels like {forecast['feels']}{unit}")
    if forecast["wind"] is not None:
        right_now.append(f"wind {forecast['wind']} {speed}")
    caption = forecast["condition"]
    if right_now:
        caption += f" · {', '.join(right_now)} now"
    compact = f"{forecast['low']}{unit}"
    if forecast["rain"] is not None:
        compact = f"{forecast['low']}° · {max(forecast['rain'], 0)}%"
    days = [{**forecast, "weekday": "Today"}, *forecast["days"]]
    rows = [day_row(f"day{index}", day) for index, day in enumerate(days)]
    return [
        {"id": "root", "component": "Column", "children": ["weather", "rule", "days"]},
        {
            "id": "weather",
            "component": "Stat",
            "icon": forecast["icon"],
            "label": f"Weather in {place['name']}",
            "value": f"{forecast['high']}{unit}",
            "compactCaption": compact,
            "caption": caption,
            "refresh": {"event": {"name": "weather-daily.refresh"}},
        },
        {"id": "rule", "component": "Divider"},
        {
            "id": "days",
            "component": "Column",
            "gap": "medium",
            "align": "stretch",
            "children": [row[0]["id"] for row in rows],
        },
        *(component for row in rows for component in row),
    ]


def day_row(row, day):
    """One day's line, its Row first. Every row gives its cells the same weights, so they line up;
    the chance of rain stands beside the icon, or under it where the card is narrow."""
    rainy = day["rain"] is not None and day["rain"] >= RAIN_WORTH_SAYING
    cells = [
        {"id": f"{row}_name", "component": "Text", "text": day["weekday"], "weight": 4},
        {
            "id": f"{row}_sky",
            "component": "Row",
            "weight": 3,
            "justify": "start",
            "children": [f"{row}_icon", *([f"{row}_rain"] if rainy else [])],
        },
        {"id": f"{row}_low", "component": "Row", "weight": 2, "justify": "end",
         "children": [f"{row}_low_text"]},
        {"id": f"{row}_high", "component": "Row", "weight": 2, "justify": "end",
         "children": [f"{row}_high_text"]},
    ]  # fmt: skip
    return [
        {
            "id": row,
            "component": "Row",
            "align": "center",
            "gap": "tight",
            "children": [cell["id"] for cell in cells],
            "@accessibility": {"label": spoken(day)},
        },
        *cells,
        {"id": f"{row}_icon", "component": "Icon", "name": day["icon"]},
        *([{"id": f"{row}_rain", "component": "Text", "variant": "caption",
            "text": f"{day['rain']}%"}] if rainy else []),
        {"id": f"{row}_low_text", "component": "Text", "tone": "muted", "text": f"{day['low']}°"},
        {"id": f"{row}_high_text", "component": "Text", "text": f"{day['high']}°"},
    ]  # fmt: skip


def spoken(day):
    """A day's row read aloud: its label stands in for the cells, so it carries their figures."""
    words = f"{day['weekday']}: {day['condition']}, {day['low']}° to {day['high']}°"
    if day["rain"] is not None and day["rain"] >= RAIN_WORTH_SAYING:
        words += f", {day['rain']}% chance of rain"
    return words


def _number(value, limit, what):
    """``value`` if it is a finite number within ``-limit..limit``, else raise."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(f"{what} is not a number")
    if abs(value) > limit:
        raise ValueError(f"{what} is out of range")
    return value
