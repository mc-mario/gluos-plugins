import importlib
import re


def handle(ctx, trigger, payload):
    words = re.compile(payload["pattern"])
    return {"two": eval("1 + 1"), "json": str(importlib.import_module("json")), "re": str(words)}
