import json


def handle(ctx, trigger, payload):
    socket = ctx.config.get("socket")
    return json.loads(json.dumps({"socket": socket}))
