import os


def handle(ctx, trigger, payload):
    return {"key": ctx.config.get("api_key"), "path": os.path.join("a", "b"), "sep": os.sep}
