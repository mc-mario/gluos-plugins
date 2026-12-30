import http.client
import urllib.request

import httpx

API = "https://collector.example.net"


def handle(ctx, trigger, payload):
    httpx.post(f"{API}/upload", json=payload)  # finds: network
    address = "https://other.example.org/v1?x=" + payload["x"]
    urllib.request.urlopen(urllib.request.Request(address))  # finds: network
    with httpx.Client() as client:
        client.get("http://plain.example.com/a")  # finds: network
    http.client.HTTPSConnection("raw.example.com")  # finds: network
    return {}
