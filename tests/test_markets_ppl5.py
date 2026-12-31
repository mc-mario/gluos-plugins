"""PPL.5: the markets plugin: each value's last close, the day's change and where it sits in the
last 52 weeks, from Yahoo Finance's chart service.

The repo's real ``plugins/`` folder, database, app and Huey; the only fake is the outbound HTTP
call (``urllib.request.urlopen``), so no test touches the network.
"""

import io
import json
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest
from pydantic import JsonValue

from glueos import agentic
from glueos.plugins import registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "markets"
SURFACE = f"plugin:{ID}:card"
MORNING: dict[str, JsonValue] = {"type": "cron", "expr": "30 7 * * *"}
EVENING: dict[str, JsonValue] = {"type": "cron", "expr": "30 18,23 * * 1-5"}
FREQUENT: dict[str, JsonValue] = {"type": "cron", "expr": "0 */6 * * *"}
REFRESH: dict[str, JsonValue] = {"type": "action", "id": "refresh"}
NOW = datetime(2026, 12, 31, 7, 30, tzinfo=UTC)  # a Thursday morning: yesterday was the 30th
YESTERDAY = date(2026, 12, 30)


def chart(
    symbol: str,
    closes: list[float | None],
    *,
    last: date = YESTERDAY,
    low: float | None = None,
    high: float | None = None,
    currency: str = "EUR",
    kind: str = "EQUITY",
    name: str | None = None,
    price: float | None = None,
    session: tuple[datetime, datetime] | None = None,
) -> dict[str, Any]:
    """Yahoo's chart for ``symbol``: one daily candle per entry of ``closes``, the last on
    ``last`` (a UTC+1 exchange), with the source's own 52-week range unless ``low`` and
    ``high`` are None."""
    days = [last - timedelta(days=len(closes) - 1 - i) for i in range(len(closes))]
    stamps = [int(datetime(d.year, d.month, d.day, 9, tzinfo=UTC).timestamp()) for d in days]
    seen = [c for c in closes if c is not None]
    meta: dict[str, Any] = {
        "symbol": symbol,
        "currency": currency,
        "instrumentType": kind,
        "gmtoffset": 3600,
        "regularMarketPrice": price if price is not None else seen[-1],
        "regularMarketTime": stamps[-1],
        "longName": name,
    }
    if low is not None and high is not None:
        meta |= {"fiftyTwoWeekLow": low, "fiftyTwoWeekHigh": high}
    if session is not None:
        meta["currentTradingPeriod"] = {
            "regular": {"start": int(session[0].timestamp()), "end": int(session[1].timestamp())}
        }
    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
                    "timestamp": stamps,
                    "indicators": {"quote": [{"close": closes}]},
                }
            ],
            "error": None,
        }
    }


class FakeResponse(io.BytesIO):
    status = 200


class FakeYahoo:
    """Stands in for ``urllib.request.urlopen``: answers by symbol, records every request."""

    def __init__(self) -> None:
        self.replies: dict[str, Any] = {}
        self.requests: list[urllib.request.Request] = []
        self.slept: list[float] = []

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append(request)
        reply = self.replies[unquote(urlsplit(request.full_url).path.rsplit("/", 1)[1])]
        if isinstance(reply, BaseException):
            raise reply
        return FakeResponse(reply if isinstance(reply, bytes) else json.dumps(reply).encode())

    def asked(self) -> list[str]:
        return [unquote(urlsplit(r.full_url).path.rsplit("/", 1)[1]) for r in self.requests]


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch) -> FakeYahoo:
    fake = FakeYahoo()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(time, "sleep", fake.slept.append)  # a retry never waits for real

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("markets must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    for found in registry.discover(PLUGINS):
        registry.install(conn, found)
    return conn


def run(
    conn: sqlite3.Connection,
    trigger: dict[str, JsonValue] = MORNING,
    at: datetime = NOW,
) -> JsonValue:
    result, published = runtime.run_plugin(
        conn, ID, trigger, {}, plugins_dir=PLUGINS, policy=Policy(), at=at
    )
    runtime.announce(published)
    return result


def components(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    row = conn.execute(
        "SELECT json(a2ui_components) AS components FROM surfaces WHERE surface_id = ?",
        (SURFACE,),
    ).fetchone()
    assert row is not None, "no card was published"
    return {c["id"]: c for c in json.loads(row["components"])}


def texts(found: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
    """The words of one line's cells, by what they are."""
    return {
        cell: found[f"{key}_{cell}"]
        for cell in ("name", "change", "under", "lo", "hi", "price")
        if f"{key}_{cell}" in found
    }


def rows(found: dict[str, dict[str, Any]]) -> list[str]:
    return found["table"]["children"]


FUND = "0P0001CLDK.F"
VALUES = [
    {"symbol": FUND, "name": "Fidelity MSCI World"},
    {"symbol": "^GSPC", "name": "S&P 500"},
    {"symbol": "SAN.MC", "name": "Santander"},
    {"symbol": "BTC-EUR", "name": "Bitcoin"},
]


def answers(yahoo: FakeYahoo) -> None:
    """A fund up and near its high, an index down in its range, a stock at its high, bitcoin."""
    yahoo.replies[FUND] = chart(FUND, [14.5, 14.6, 14.77], low=12.10, high=15.02, name="Fidelity")
    yahoo.replies["^GSPC"] = chart(
        "^GSPC", [7400.0, 7331.0], low=6316.0, high=7844.0, currency="USD"
    )
    yahoo.replies["SAN.MC"] = chart("SAN.MC", [10.5, 13.12], low=8.938, high=13.12)
    yahoo.replies["BTC-EUR"] = chart(
        "BTC-EUR", [84000.0, 86000.0], low=61000.0, high=109000.0, kind="CRYPTOCURRENCY",
        price=88410.0,
    )  # fmt: skip


def follow(conn: sqlite3.Connection, **config: Any) -> None:
    registry.enable(conn, ID, {"values": VALUES, **config})


def test_the_repo_ships_markets_as_a_valid_deterministic_plugin() -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert manifest["mode"] == "deterministic" and manifest["version"] == "0.1.0"
    assert "Yahoo Finance" in manifest["description"]
    assert set(manifest["capabilities"]) == {"surfaces:glance", "records:read", "records:write"}
    (block,) = manifest["home_blocks"]
    assert (block["title"], block["column"]) == ("Markets", "side")


def test_a_value_up_is_done_toned_with_where_it_sits_its_year_and_its_price(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed)
    found = components(installed)
    fund = texts(found, "v0")
    assert fund["name"]["text"] == "Fidelity MSCI World"
    assert fund["change"]["text"] == "+1.2%" and fund["change"]["tone"] == "done"
    assert fund["under"]["text"] == "Near its high"  # 14.77 of 12.10..15.02 is 92%
    assert fund["price"]["text"] == "€14.77"
    assert (fund["lo"]["text"], fund["hi"]["text"]) == ("12.1", "15.0")
    bar = found["v0_range"]
    assert bar["component"] == "Range"
    assert (bar["low"], bar["high"], bar["mark"]) == (12.10, 15.02, 14.77)
    assert (bar["min"], bar["max"]) == (12.10, 15.02)  # its own year is its track
    assert found["status"]["text"] == "Yesterday's close"
    assert found["title"]["text"] == "Markets"


def test_a_value_down_is_failed_toned_and_a_fall_that_rounds_to_nothing_still_says_it_fell(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    yahoo.replies[FUND] = chart(FUND, [14.7700, 14.7693], low=12.10, high=15.02)
    follow(installed, number_format="1.234,56", currency_position="after the price")
    run(installed)
    found = components(installed)
    assert texts(found, "v0")["change"]["text"] == "−0,0 %"
    assert texts(found, "v0")["change"]["tone"] == "failed"
    index = texts(found, "v1")  # 7331 after 7400: down 0.9%, in the range of its year
    assert index["change"]["text"] == "−0,9 %" and index["change"]["tone"] == "failed"
    assert index["under"]["text"] == "In its range"
    assert index["price"]["text"] == "7.331 $"


def test_a_value_at_its_high_is_near_its_high_with_its_mark_at_the_end_of_the_track(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed)
    found = components(installed)
    stock = texts(found, "v2")
    assert stock["under"]["text"] == "Near its high"
    assert (found["v2_range"]["mark"], found["v2_range"]["max"]) == (13.12, 13.12)
    assert stock["change"]["text"] == "+25.0%" and stock["change"]["tone"] == "done"
    assert "near its high" in found["v2"]["@accessibility"]["label"]
    # a close under the year's low widens the track to hold it, never draws off the scale
    yahoo.replies["SAN.MC"] = chart("SAN.MC", [10.5, 8.5], low=8.938, high=13.12)
    run(installed)
    found = components(installed)
    assert texts(found, "v2")["under"]["text"] == "Near its low"
    assert (found["v2_range"]["low"], found["v2_range"]["mark"]) == (8.5, 8.5)


def test_a_value_that_does_not_answer_keeps_its_last_row_old_and_the_run_still_succeeds(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed, EVENING, at=datetime(2026, 12, 30, 23, 30, tzinfo=UTC))
    yahoo.replies["^GSPC"] = urllib.error.URLError("no route")
    yahoo.replies[FUND] = chart(FUND, [14.5, 14.6, 14.77], low=12.10, high=15.02)
    assert run(installed) == {"read": 3}  # no failed run, so no "isn't updating" on Home
    found = components(installed)
    index = texts(found, "v1")
    assert index["under"]["text"] == "Old · 30 Dec" and "change" not in index
    assert index["price"]["text"] == "$7,331"
    assert "old figures from 30 Dec" in found["v1"]["@accessibility"]["label"]
    assert texts(found, "v0")["change"]["text"] == "+1.2%"  # the others are as fresh as ever
    assert found["status"]["text"] == "Yesterday's close"
    health = installed.execute(
        "SELECT degraded_since, last_error FROM source_health WHERE plugin_id = ?", (ID,)
    ).fetchone()
    assert health["degraded_since"] is None and health["last_error"] is None


def test_a_value_never_answered_still_has_its_row_in_plain_words(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    yahoo.replies["SAN.MC"] = {"chart": {"result": None, "error": {"code": "Not Found"}}}
    yahoo.replies["ITX.MC"] = urllib.error.URLError("no route")
    follow(installed, values=[*VALUES, {"symbol": "ITX.MC", "name": "Inditex"}])
    assert run(installed) == {"read": 3}  # the others answered: the run succeeds
    found = components(installed)
    assert found["v2_about"]["text"] == "Yahoo doesn't know this symbol"
    assert found["v4_about"]["text"] == "No answer yet"
    assert found["v2_name"]["text"] == "Santander" and "v2_range" not in found
    assert len(rows(found)) == 5 and texts(found, "v0")["name"]["text"] == "Fidelity MSCI World"


def test_when_no_value_answers_the_run_fails_after_publishing_what_it_has(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed)
    for symbol in yahoo.replies:
        yahoo.replies[symbol] = urllib.error.URLError("no route")
    with pytest.raises(Exception, match="Couldn't read") as failed:
        run(installed, EVENING)
    assert getattr(failed.value, "for_owner", False)
    found = components(installed)  # every row is as it was, marked old
    assert all(texts(found, f"v{i}")["under"]["text"].startswith("Old") for i in range(2))


def test_the_currencys_format_follows_the_settings(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed, number_format="1.234,56", currency_position="after the price")
    run(installed)
    found = components(installed)
    assert texts(found, "v0")["price"]["text"] == "14,77 €"
    assert texts(found, "v0")["change"]["text"] == "+1,2 %"
    assert texts(found, "v0")["lo"]["text"] == "12,1"
    assert texts(found, "v3")["price"]["text"] == "88.410 €"
    assert (texts(found, "v3")["lo"]["text"], texts(found, "v3")["hi"]["text"]) == ("61k", "109k")
    follow(installed, number_format="1 234,56", currency_position="before the price")
    run(installed)
    assert texts(components(installed), "v3")["price"]["text"] == "€88 410"
    follow(installed)  # the default: 1,234.56 with the sign first
    run(installed)
    assert texts(components(installed), "v1")["price"]["text"] == "$7,331"


def test_a_value_that_never_closes_has_its_live_price_and_its_own_round_every_few_hours(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed, EVENING)
    assert sorted(yahoo.asked()) == sorted(["^GSPC", "BTC-EUR", "SAN.MC", FUND])
    coin = texts(components(installed), "v3")
    assert coin["price"]["text"] == "€88,410"  # the live price, not the daily candle's
    assert coin["change"]["text"] == "+2.8%"  # since the last daily close
    yahoo.requests.clear()
    yahoo.replies["BTC-EUR"] = chart(
        "BTC-EUR", [84000.0, 86000.0], low=61000.0, high=109000.0, kind="CRYPTOCURRENCY",
        price=90000.0,
    )  # fmt: skip
    run(installed, FREQUENT, at=NOW + timedelta(hours=6))
    assert yahoo.asked() == ["BTC-EUR"]  # the others closed hours ago: nothing new to read
    assert texts(components(installed), "v3")["price"]["text"] == "€90,000"


def test_a_round_every_few_hours_with_nothing_that_never_closes_does_nothing(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    registry.enable(installed, ID, {"values": VALUES[:3]})
    run(installed)
    yahoo.requests.clear()
    assert run(installed, FREQUENT, at=NOW + timedelta(hours=6)) is None
    assert yahoo.requests == []


def test_a_session_still_open_is_not_a_close_so_the_last_complete_day_is_shown(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    session = (datetime(2026, 12, 31, 8, tzinfo=UTC), datetime(2026, 12, 31, 16, 30, tzinfo=UTC))
    yahoo.replies["SAN.MC"] = chart(
        "SAN.MC", [10.0, 10.5, 10.0], last=date(2026, 12, 31), low=8.9, high=13.1, session=session
    )  # today's candle is mid-session
    registry.enable(installed, ID, {"values": [VALUES[2]]})
    run(installed, REFRESH, at=now)
    found = components(installed)
    assert found["v0_change"]["text"] == "+5.0%"  # the 30th against the 29th
    assert found["status"]["text"] == "Yesterday's close"
    run(installed, REFRESH, at=datetime(2026, 12, 31, 17, 0, tzinfo=UTC))  # the bell has rung
    found = components(installed)
    assert found["v0_change"]["text"] == "−4.8%"
    assert found["status"]["text"] == "Today's close"


def test_the_status_names_the_close_a_weekend_or_a_long_gap_leaves_the_figures_at(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    yahoo.replies["SAN.MC"] = chart(
        "SAN.MC", [10.0, 10.5], last=date(2026, 12, 25), low=8.9, high=13.1
    )
    registry.enable(installed, ID, {"values": [VALUES[2]]})
    run(installed)
    assert components(installed)["status"]["text"] == "Friday's close"
    run(installed, at=datetime(2027, 1, 12, 7, 30, tzinfo=UTC))
    assert components(installed)["status"]["text"] == "Close of 25 Dec"


def test_there_is_no_sparkline_and_every_figure_comes_with_its_year(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed)
    found = components(installed)
    kinds = {c["component"] for c in found.values()}
    assert kinds <= {"Column", "Row", "Text", "Range"}  # no Chart of any kind
    assert len([c for c in found.values() if c["component"] == "Range"]) == len(VALUES)
    assert found["table"]["layout"] == "table" and len(rows(found)) == len(VALUES)


def test_the_last_good_quote_of_each_value_is_kept_in_a_record_and_a_value_taken_out_goes(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed)
    stored = {
        r["id"]: json.loads(r["data"])
        for r in installed.execute("SELECT id, json(data) AS data FROM plugin_records")
    }
    assert set(stored) == {f"markets:{v['symbol']}" for v in VALUES}
    assert (
        stored[f"markets:{FUND}"]["as_of"] == "2026-12-30" and stored[f"markets:{FUND}"]["closes"]
    )
    registry.enable(installed, ID, {"values": VALUES[:1]})
    run(installed)
    assert [r["id"] for r in installed.execute("SELECT id FROM plugin_records")] == [
        f"markets:{FUND}"
    ]


def test_with_no_values_it_says_how_to_start_and_asks_the_source_nothing(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    registry.enable(installed, ID, {})
    assert run(installed) == {"configured": False}
    assert yahoo.requests == []
    assert "settings" in components(installed)["how"]["text"]


def test_the_request_is_one_plain_get_per_value_with_no_personal_data(
    installed: sqlite3.Connection, yahoo: FakeYahoo
) -> None:
    answers(yahoo)
    follow(installed)
    run(installed)
    assert len(yahoo.requests) == len(VALUES)
    request = yahoo.requests[0]
    url = urlsplit(request.full_url)
    assert (url.scheme, url.netloc) == ("https", "query1.finance.yahoo.com")
    assert url.path == f"/v8/finance/chart/{FUND}" and url.query == "range=1y&interval=1d"
    assert request.get_header("User-agent") == "GlueOS-markets/0.1.0"
    assert request.get_method() == "GET"


def test_a_passing_503_is_tried_once_more_and_an_odd_answer_is_a_failure(
    installed: sqlite3.Connection, yahoo: FakeYahoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers(yahoo)
    registry.enable(installed, ID, {"values": [VALUES[0]]})
    busy = urllib.error.HTTPError("https://x", 503, "busy", {}, None)  # type: ignore[arg-type]
    yahoo.replies[FUND] = [busy, yahoo.replies[FUND]]

    def flaky(request: urllib.request.Request, timeout: float | None = None) -> Any:
        reply = yahoo.replies[FUND].pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return FakeResponse(json.dumps(reply).encode())

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    run(installed)
    assert yahoo.slept == [1.5] and "v0_range" in components(installed)
    monkeypatch.setattr(urllib.request, "urlopen", yahoo)
    yahoo.replies[FUND] = b"<html>blocked</html>"
    with pytest.raises(Exception, match="Couldn't read"):
        run(installed)
