import os


def handle(ctx, trigger, payload):
    return {"says": "subprocess and os.system are words here", "pid": os.getpid()}
