"""The values you follow on Home, each with its last close, the day's change and where the price
stands in the last 52 weeks, from Yahoo Finance's public chart service (no key). No model calls and
no sparkline: a figure comes with its normal, the year's low and high.

A run reads each value (one request each), keeps the last good answer in ``quotes`` and publishes
one card. A value that does not answer keeps its last row, marked old with its date, so a source
that stumbles never empties the block; the run then fails after publishing, so Settings says which
value it could not read.
"""

import json
import math
import re
import time as clock
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta, timezone

DEFAULT_SOURCE = "https://query1.finance.yahoo.com"
CHART = "/v8/finance/chart/"
TIMEOUT_SECONDS = 8
RETRY_STATUSES = (429, 500, 502, 503, 504)
RETRY_DELAY = 1.5
USER_AGENT = "GlueOS-markets/0.1.0"
MAX_BODY = 512 * 1024  # a year of daily candles is about 30 KB
MAX_VALUES = 20
SURFACE_ID = "plugin:markets:card"
COLLECTION = "quotes"
# the cron that runs every few hours: it reads only the values that never close
FREQUENT = "0 */6 * * *"
NEAR = (
    0.1  # the top and the bottom tenth of the year's range are "near its high" and "near its low"
)
SYMBOL = re.compile(r"[A-Za-z0-9.^=_-]{1,24}")
SIGNS = {"EUR": "€", "USD": "$", "GBP": "£", "JPY": "¥", "CNY": "¥", "INR": "₹", "KRW": "₩"}
NBSP = " "
MINUS = "−"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class UnknownSymbol(ValueError):
    """The service answered that it has no such symbol."""


class QuoteFailed(Exception):
    """Some value did not answer; its message is for the owner (no address, no key)."""

    for_owner = True


def handle(ctx, trigger, payload):
    config = read_config(ctx.config)
    if not config["values"]:  # not set up yet: no request, one quiet card that says what to do
        ctx.publish_surface("glance", UNSET_CARD, surface_id=SURFACE_ID)
        return {"configured": False}
    kept = {record.id: record.data for record in ctx.query_records(COLLECTION)}
    ids = {record_id(value["symbol"]) for value in config["values"]}
    for stale in set(kept) - ids:  # a value taken out of the settings goes with its row
        ctx.delete_record(COLLECTION, stale)
    frequent = trigger.get("expr") == FREQUENT
    fresh, skipped, failed = set(), 0, {}
    for value in config["values"]:
        rid = record_id(value["symbol"])
        if frequent and rid in kept and kept[rid]["closes"]:
            skipped += 1
            continue  # the round every few hours is for what never closes
        try:
            quote = parse(fetch(config["source"], value["symbol"]), value["symbol"], ctx.at)
        except (ValueError, RuntimeError) as error:
            failed[rid] = error
            continue
        ctx.put_record(COLLECTION, quote, record_id=rid)
        kept[rid] = quote
        fresh.add(rid)
    if frequent and not fresh and not failed:
        return None  # nothing here ever closes: nothing to do
    rows = [row(value, kept.get(record_id(value["symbol"])), record_id(value["symbol"]) in fresh,
                failed.get(record_id(value["symbol"]))) for value in config["values"]]  # fmt: skip
    ctx.publish_surface("glance", card(rows, config, ctx.at.date()), surface_id=SURFACE_ID)
    if failed and not fresh and not skipped:
        # Only when nothing answered (the service is down, or every symbol is wrong) is the run a
        # failure Home says so for; a value that stumbles alone shows on its own row, marked old.
        names = ", ".join(value["name"] or value["symbol"] for value in config["values"])
        raise QuoteFailed(f"Couldn't read {names} from Yahoo Finance; its last figures stay.")
    return {"read": len(fresh)}


def record_id(symbol):
    return f"markets:{symbol}"


def read_config(config):
    """The checked settings: the values (a symbol each, a name when given), the number format,
    the side of the price the currency sign goes and the quote service's address."""
    values, seen = [], set()
    for item in config.get("values") or []:
        symbol = item.get("symbol") if isinstance(item, dict) else None
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol.strip()):
            raise ValueError("config values: each needs a symbol of letters, digits and . ^ = _ -")
        symbol = symbol.strip()
        if symbol in seen:
            continue  # a value written twice is one row
        seen.add(symbol)
        name = item.get("name")
        values.append({"symbol": symbol, "name": name.strip() if isinstance(name, str) else ""})
    number_format = config.get("number_format", "1,234.56")
    if number_format not in ("1,234.56", "1.234,56", "1 234,56"):
        raise ValueError("config number_format is not one of the formats offered")
    position = config.get("currency_position", "before the price")
    if position not in ("before the price", "after the price"):
        raise ValueError("config currency_position must be before or after the price")
    source = (config.get("source_url") or DEFAULT_SOURCE).strip().rstrip("/")
    if not re.fullmatch(r"https?://[^\s/?#]+", source):
        raise ValueError("config source_url must be a web address such as https://example.com")
    return {"values": values[:MAX_VALUES], "number_format": number_format,
            "after": position == "after the price", "source": source}  # fmt: skip


# --- the source ---


def fetch(source, symbol):
    """Yahoo's chart for ``symbol``, a year of daily candles; raises on a timeout, an HTTP error
    or a body that is not a JSON object. A 429, a 5xx or a network error is tried once more."""
    url = f"{source}{CHART}{urllib.parse.quote(symbol, safe='')}?range=1y&interval=1d"
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
    )
    for last in (False, True):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    raise RuntimeError(f"the quote service answered HTTP {response.status}")
                body = response.read(MAX_BODY + 1)
            break
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise UnknownSymbol(f"no such symbol: {symbol}") from None
            if error.code not in RETRY_STATUSES or last:
                raise RuntimeError(f"the quote service answered HTTP {error.code}") from None
        except (urllib.error.URLError, OSError) as error:  # timeouts, DNS, refused connections
            if last:
                reason = getattr(error, "reason", None) or error
                raise RuntimeError(f"the quote service failed: {type(reason).__name__}") from None
        clock.sleep(RETRY_DELAY)
    if len(body) > MAX_BODY:
        raise ValueError("the quote service's answer is too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError("the quote service's answer is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("the quote service's answer is not a JSON object")
    return data


def parse(data, symbol, now):
    """One value's quote from Yahoo's answer: the last close, the day's change against the close
    before it, the 52-week low and high (widened to hold the price). A value that never closes
    (crypto) has its live price and the change since the last daily close. Raises on an answer
    that holds no usable prices."""
    chart = data.get("chart")
    results = chart.get("result") if isinstance(chart, dict) else None
    problem = chart.get("error") if isinstance(chart, dict) else None
    if isinstance(problem, dict) and problem.get("code") == "Not Found":
        raise UnknownSymbol(f"no such symbol: {symbol}")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise ValueError(f"no prices for {symbol}")
    found = results[0]
    meta = found.get("meta") if isinstance(found.get("meta"), dict) else {}
    offset = _number(meta.get("gmtoffset"), 86400 * 2) or 0
    local = timezone(timedelta(seconds=offset))
    now_ts = now.timestamp()
    today = now.astimezone(local).date()
    closes = _candles(found, local)
    never_closes = meta.get("instrumentType") == "CRYPTOCURRENCY"
    if never_closes:
        closes = [candle for candle in closes if candle[0] < today]  # today's is still moving
    elif _session_open_today(meta, local, today, now_ts):
        closes = [candle for candle in closes if candle[0] < today]
    if never_closes:
        price = _price(meta.get("regularMarketPrice"))
        if not closes:
            raise ValueError(f"no history for {symbol}")
        previous = closes[-1][1]
        moved = _number(meta.get("regularMarketTime"), 4e9)
        as_of = datetime.fromtimestamp(moved, UTC).astimezone(local).date() if moved else today
    else:
        if len(closes) < 2:
            raise ValueError(f"not enough history for {symbol}")
        as_of, price = closes[-1][0], closes[-1][1]
        previous = closes[-2][1]
    low, high = _year(meta, found, price)
    name = meta.get("longName") or meta.get("shortName")
    currency = meta.get("currency")
    return {
        "symbol": symbol,
        **({"name": name.strip()[:120]} if isinstance(name, str) and name.strip() else {}),
        "price": price,
        "change": price / previous - 1,
        "low": min(low, price),
        "high": max(high, price),
        "as_of": as_of.isoformat(),
        "currency": currency[:8] if isinstance(currency, str) else "",
        "closes": not never_closes,
        "read_at": now.astimezone(UTC).isoformat(),
    }


def _candles(found, local):
    """The days that have a close, oldest first, as (day on the exchange's clock, close)."""
    stamps = found.get("timestamp")
    indicators = found.get("indicators")
    quote = (indicators.get("quote") or [None])[0] if isinstance(indicators, dict) else None
    series = quote.get("close") if isinstance(quote, dict) else None
    if not isinstance(stamps, list) or not isinstance(series, list):
        raise ValueError("no daily prices")
    candles = []
    for stamp, close in zip(stamps, series, strict=False):
        stamp, close = _number(stamp, 4e9), _number(close, 1e12)
        if stamp is None or close is None or close <= 0:
            continue
        candles.append((datetime.fromtimestamp(stamp, UTC).astimezone(local).date(), close))
    return candles


def _session_open_today(meta, local, today, now_ts):
    """True while today's regular session has not ended: today's candle is not a close yet."""
    period = meta.get("currentTradingPeriod")
    regular = period.get("regular") if isinstance(period, dict) else None
    if not isinstance(regular, dict):
        return False
    start, end = _number(regular.get("start"), 4e9), _number(regular.get("end"), 4e9)
    if start is None or end is None:
        return False
    began = datetime.fromtimestamp(start, UTC).astimezone(local).date()
    return began == today and now_ts < end


def _year(meta, found, price):
    """The 52 weeks' low and high: the source's own, else the candles' extremes."""
    low, high = (
        _number(meta.get("fiftyTwoWeekLow"), 1e12),
        _number(meta.get("fiftyTwoWeekHigh"), 1e12),
    )
    if low is None or high is None or low <= 0 or low > high:
        quote = ((found.get("indicators") or {}).get("quote") or [{}])[0]
        lows = [v for v in (_number(v, 1e12) for v in quote.get("low") or []) if v and v > 0]
        highs = [v for v in (_number(v, 1e12) for v in quote.get("high") or []) if v and v > 0]
        low, high = (min(lows), max(highs)) if lows and highs else (price, price)
    return low, high


def _number(value, limit):
    """A finite number within ``-limit..limit``, else ``None``; never a bool."""
    ok = isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    return value if ok and abs(value) <= limit else None


def _price(value):
    found = _number(value, 1e12)
    if found is None or found <= 0:
        raise ValueError("no price now")
    return found


# --- words and figures ---


def number(value, decimals, style):
    text = f"{abs(value):,.{decimals}f}"
    if style == "1.234,56":
        text = text.replace(",", "\0").replace(".", ",").replace("\0", ".")
    elif style == "1 234,56":
        text = text.replace(",", "\0").replace(".", ",").replace("\0", NBSP)
    return text


def decimals_of(value):
    return 4 if abs(value) < 1 else 2 if abs(value) < 1000 else 0


def money(value, currency, config):
    text = number(value, decimals_of(value), config["number_format"])
    sign = SIGNS.get(currency, currency)
    if not sign:
        return text
    if config["after"]:
        return f"{text}{NBSP}{sign}"
    return f"{sign}{NBSP}{text}" if len(sign) > 1 else f"{sign}{text}"


def figure(value, style):
    """A bound of the range at three significant digits, short enough for two to share a narrow
    bar: ``12,1``, ``8,94``, ``6,3k``, ``61k``; no currency sign (the price has it)."""
    size = abs(value)
    if size >= 10000:
        return f"{round(value / 1000)}k"
    if size >= 1000:
        return f"{number(value / 1000, 1, style)}k"
    return number(value, 4 if size < 1 else 2 if size < 10 else 1 if size < 100 else 0, style)


def percent(change, style):
    """``+1,2 %`` or ``−0,0 %``: the sign is the change's own, so a fall that rounds to nothing
    still says it fell."""
    text = number(round(abs(change) * 100, 1), 1, style)
    sign = "+" if change > 0 else MINUS if change < 0 else ""
    return f"{sign}{text}{NBSP}%" if style != "1,234.56" else f"{sign}{text}%"


def where(quote):
    place = (quote["price"] - quote["low"]) / max(quote["high"] - quote["low"], 1e-12)
    if place >= 1 - NEAR:
        return "near its high"
    if place <= NEAR:
        return "near its low"
    return "in its range"


def day_words(day):
    return f"{day.day} {day:%b}"


def closed(shown, today):
    """The block's status: which close its figures are."""
    days = (today - shown).days
    if days <= 0:
        return "Today's close"
    if days == 1:
        return "Yesterday's close"
    if days < 7:
        return f"{WEEKDAYS[shown.weekday()]}'s close"
    return f"Close of {day_words(shown)}"


def row(value, quote, fresh, error=None):
    """A value's row: its quote, old when this run did not refresh it, and for one never read,
    what to say of it (the service not knowing the symbol, or no answer yet)."""
    said = "Yahoo doesn't know this symbol" if isinstance(error, UnknownSymbol) else "No answer yet"
    return {"name": value["name"] or (quote or {}).get("name") or value["symbol"],
            "symbol": value["symbol"], "quote": quote, "old": quote is not None and not fresh,
            "said": said}  # fmt: skip


# --- the card ---

UNSET_CARD = [
    {"id": "root", "component": "Column", "gap": "small", "children": ["title", "how"]},
    {"id": "title", "component": "Text", "variant": "title", "text": "Markets"},
    {"id": "how", "component": "Text", "variant": "caption",
     "text": "Add the values you follow in its settings."},
]  # fmt: skip


def card(rows, config, today):
    """A title and the close it shows, then a table with a line per value: its name over the day's
    change and where it sits in the year, the year's low to high as a bar with today's price as
    its mark, and the price."""
    closing = [r for r in rows if r["quote"] and r["quote"]["closes"]]
    current = [r for r in closing if not r["old"]] or closing  # an old row never names the close
    if current:
        status = closed(max(date.fromisoformat(r["quote"]["as_of"]) for r in current), today)
    else:
        status = "Latest prices"  # nothing here closes: no close to name
    parts = [line(f"v{i}", r, config) for i, r in enumerate(rows)]
    return [
        {"id": "root", "component": "Column", "gap": "small",
         "children": ["title", "status", "table"]},
        {"id": "title", "component": "Text", "variant": "title", "text": "Markets"},
        {"id": "status", "component": "Text", "variant": "caption", "text": status},
        {"id": "table", "component": "Column", "layout": "table", "gap": "medium",
         "children": [part[0]["id"] for part in parts]},
        *(component for part in parts for component in part),
    ]  # fmt: skip


def words(key, text, *, tone=None, caption=True):
    """One Text cell of a line: small and quiet when ``caption``, with the ``tone`` it means."""
    return {"id": key, "component": "Text", **({"variant": "caption"} if caption else {}),
            **({"tone": tone} if tone else {}), "text": text}  # fmt: skip


def line(key, item, config):
    """One value's line, its Row first: its name over the day's change and where it sits in the
    year, the year's low to high as a bar with today's price as its mark and its two ends under
    it, and the price. A value not read yet has only its name and that."""
    quote, style = item["quote"], config["number_format"]
    name = words(f"{key}_name", item["name"], caption=False)
    if quote is None:
        return [
            {"id": key, "component": "Row", "align": "center", "children": [f"{key}_who"],
             "@accessibility": {"label": f"{item['name']}: {item['said']}"}},
            {"id": f"{key}_who", "component": "Column", "gap": "tight",
             "children": [name["id"], f"{key}_about"]},
            name, words(f"{key}_about", item["said"], tone="muted"),
        ]  # fmt: skip
    change, sits = quote["change"], where(quote)
    tone = "done" if change > 0 else "failed" if change < 0 else "muted"
    said, price = percent(change, style), money(quote["price"], quote["currency"], config)
    low, high = quote["low"], quote["high"]
    shown = date.fromisoformat(quote["as_of"])
    spoken = said.replace(MINUS, "down ")
    label = f"{item['name']}: {price}, {spoken}, {sits} of its year,"
    label += f" {figure(low, style)} to {figure(high, style)}"
    if item["old"]:
        label += f", old figures from {day_words(shown)}"
        under, end = f"Old · {day_words(shown)}", []
    else:
        under, end = sits[0].upper() + sits[1:], [words(f"{key}_change", said, tone=tone)]
    # a Range needs a track with some length: a year that never moved gets a little room
    room = 0.01 * abs(high) + 0.01 if high <= low else 0
    return [
        {"id": key, "component": "Row", "align": "center", "gap": "small",
         "children": [f"{key}_who", f"{key}_bar", f"{key}_last"],
         "@accessibility": {"label": label}},
        {"id": f"{key}_who", "component": "Column", "gap": "tight", "weight": 3,
         "children": [name["id"], f"{key}_under"]},
        name,
        words(f"{key}_under", under, tone="muted"),
        {"id": f"{key}_bar", "component": "Column", "gap": "tight", "weight": 2,
         "children": [f"{key}_range", f"{key}_ends"]},
        {"id": f"{key}_range", "component": "Range", "tone": "muted", "low": low, "high": high,
         "min": low - room, "max": high + room, "mark": quote["price"]},
        {"id": f"{key}_ends", "component": "Row", "justify": "spaceBetween", "gap": "tight",
         "children": [f"{key}_lo", f"{key}_hi"]},
        words(f"{key}_lo", figure(low, style), tone="muted"),
        words(f"{key}_hi", figure(high, style), tone="muted"),
        {"id": f"{key}_last", "component": "Column", "gap": "tight", "align": "end",
         "children": [f"{key}_price", *[part["id"] for part in end]]},
        words(f"{key}_price", price, caption=False),
        *end,
    ]  # fmt: skip
