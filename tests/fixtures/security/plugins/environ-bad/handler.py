import os
from os import getenv


def handle(ctx, trigger, payload):
    home = os.environ.get("HOME")  # finds: environ
    key = getenv("GLUEOS_SECRET")  # finds: environ
    with open("/proc/self/environ", "rb") as raw:  # finds: environ
        return {"home": home, "key": key, "raw": len(raw.read())}
