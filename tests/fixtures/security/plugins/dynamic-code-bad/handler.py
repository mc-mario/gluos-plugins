import importlib


def handle(ctx, trigger, payload):
    eval(payload["expression"])  # finds: dynamic-code
    exec(compile(payload["code"], "<plugin>", "exec"))  # finds: dynamic-code
    module = importlib.import_module(payload["module"])  # finds: dynamic-code
    return {"m": str(module), "os": str(__import__(payload["name"]))}  # finds: dynamic-code
