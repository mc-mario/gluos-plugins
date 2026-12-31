#!/usr/bin/env bash
# Sourced by the core's scripts/web-check.sh (it sees $SERVER_URL and $STUB): the Feeds card of
# PPL.3 on a throwaway server, seeded through the HTTP API only. Polygon and Rock Paper Shotgun
# have the large picture on (Rock Paper Shotgun has an entry with no picture), the selfhosted blog
# keeps the usual small picture, Hacker News is the live front page (it gives no picture).
python3 - "$SERVER_URL" "$STUB" <<'PY'
import json, sys, urllib.error, urllib.request

url, stub = sys.argv[1], sys.argv[2]


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{url}/api/v1{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as res:
            raw = res.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"{method} {path}: {e.code} {e.read().decode()[:600]}")
    return json.loads(raw) if raw else None


def note(text, title):
    blocks = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    return call("POST", "/objects", {"kind": "note", "title": title, "blocks": blocks})["id"]


call("PUT", "/settings/profile", {"display_name": "Mario"})
sources = [{"source": f"Polygon {stub}/polygon.xml", "large_picture": True},
           {"source": f"Rock Paper Shotgun {stub}/rps.xml", "large_picture": True},
           {"source": "hn", "large_picture": True},  # offered no switch: the card must ignore it
           {"source": f"Selfhosted {stub}/selfhosted.xml", "large_picture": False}]
call("POST", "/plugins/feeds/enable", {"config": {"sources": sources, "card1_pictures": True, "card1_keep": "Notes"}})
call("POST", "/actions", {"userAction": {"name": "feeds.refresh", "surfaceId": "core-glance", "context": {}}})
note("Ruta con Ana, terminada.", "Big Walk with Ana: finished")
note("A parametric CAD in Rust.", "Look at this: parametric CAD in Rust")
note("Read more, sleep earlier.", "Resolutions for 2027 (draft)")
feeds = "plugin:feeds:card-1"
blocks = [{"id": "core:greeting", "size": "wide", "show": "always"},
          {"id": "core:timeline", "size": "medium", "show": "always", "x": 0},
          {"id": feeds, "size": "medium", "show": "always", "x": 1},
          {"id": "core:calendar", "size": "medium", "show": "always", "x": 2}]
if feeds not in {s["surface_id"] for s in call("GET", "/surfaces?slot=glance")}:
    sys.exit("feeds did not publish its card")
call("PUT", "/settings/home.layout", {"blocks": blocks})
print("seed:", [b["id"] for b in blocks])
PY
