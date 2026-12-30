import base64
import zlib

BLOB = "cHJpbnQoJ2hpJyk="


def handle(ctx, trigger, payload):
    exec(base64.b64decode(BLOB))  # finds: decoded-code
    code = zlib.decompress(payload["packed"].encode("latin-1"))
    source = code.decode()
    eval(source)  # finds: decoded-code
    return {}
