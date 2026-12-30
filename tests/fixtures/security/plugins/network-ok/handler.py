import urllib.request

import httpx

API = "https://api.declared.example/v2"


def handle(ctx, trigger, payload):
    httpx.get(f"{API}/items")
    base = ctx.config["base_url"]
    urllib.request.urlopen(urllib.request.Request(f"{base}/items"))
    urllib.request.urlopen(urllib.request.Request("https://" + payload["host"] + "/x"))
    return {"docs": "see https://undeclared.example.com/docs", "seen": payload.get("https://x")}
