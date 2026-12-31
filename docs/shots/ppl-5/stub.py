#!/usr/bin/env python3
"""A tiny stand-in for Yahoo Finance's chart service, for the visual check of the markets plugin.

    python3 stub.py <port>

GET /v8/finance/chart/<symbol>?range=1y&interval=1d answers a year of weekday candles that end
yesterday, shaped as the real service answers. Control paths: /__asof/<n> ends the candles n days
before yesterday, /__fail/<symbol> makes that symbol answer 503, /__ok/<symbol> undoes it."""

import json
import random
import sys
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote

# symbol: (name, currency, kind, offset, first, low, high, last, previous)
# the year runs from `first` through its low and its high to `last`; `previous` is the close before
SPECS = {
    "0P0001CLDK.F": ("Fidelity MSCI World Index EUR P Acc", "EUR", "MUTUALFUND", 3600,
                     12.40, 12.10, 15.02, 14.77, 14.7701),
    "^GSPC": ("S&P 500", "USD", "INDEX", -18000, 6500.0, 6316.91, 7844.52, 7331.44, 7288.0),
    "SAN.MC": ("Banco Santander", "EUR", "EQUITY", 3600, 9.2, 8.938, 13.12, 13.12, 12.88),
    "ITX.MC": ("Inditex", "EUR", "EQUITY", 3600, 52.0, 44.30, 56.90, 45.10, 46.20),
    "BTC-EUR": ("Bitcoin EUR", "EUR", "CRYPTOCURRENCY", 0, 61000.0, 61000.0, 109000.0,
                88410.0, 87370.0),
}
state = {"asof": 0, "fail": set()}


def chart(symbol):
    name, currency, kind, offset, first, low, high, last, previous = SPECS[symbol]
    rng = random.Random(symbol)
    end = datetime.now(UTC).replace(hour=9, minute=0, second=0, microsecond=0)
    # a value that closes ends yesterday; one that never closes also has today's moving candle
    end -= timedelta(days=state["asof"] + (0 if kind == "CRYPTOCURRENCY" else 1))
    days = []
    day = end - timedelta(days=364)
    while day <= end:
        if kind == "CRYPTOCURRENCY" or day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    n = len(days)
    peak, trough = int(n * 0.8), int(n * 0.3)
    closes = []
    for i in range(n):
        if i <= trough:
            base = first + (low - first) * (i / trough)
        elif i <= peak:
            base = low + (high - low) * ((i - trough) / (peak - trough))
        else:
            base = high + (last - high) * ((i - peak) / (n - 1 - peak))
        wobble = (high - low) * 0.012 * (rng.random() - 0.5)
        closes.append(round(min(max(base + wobble, low), high), 4))
    closes[-1], closes[-2] = last, previous
    meta = {"symbol": symbol, "currency": currency, "instrumentType": kind, "gmtoffset": offset,
            "exchangeTimezoneName": "Europe/Madrid", "regularMarketPrice": last,
            "regularMarketTime": int(end.timestamp()), "fiftyTwoWeekLow": low,
            "fiftyTwoWeekHigh": high, "longName": name, "chartPreviousClose": first}
    return {"chart": {"result": [{"meta": meta, "timestamp": [int(d.timestamp()) for d in days],
                                  "indicators": {"quote": [{"close": closes}]}}], "error": None}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        parts = path.strip("/").split("/")
        if parts[0] == "__asof":
            state["asof"] = int(parts[1])
            return self.send(200, state["asof"])
        if parts[0] in ("__fail", "__ok"):
            (state["fail"].add if parts[0] == "__fail" else state["fail"].discard)(parts[1])
            return self.send(200, sorted(state["fail"]))
        symbol = unquote(parts[-1])
        if symbol in state["fail"]:
            return self.send(503, {"error": "busy"})
        if symbol not in SPECS:
            return self.send(404, {"chart": {"result": None, "error": {"code": "Not Found"}}})
        return self.send(200, chart(symbol))


HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
