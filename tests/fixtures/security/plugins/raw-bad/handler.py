import socket  # finds: raw
from ctypes import CDLL  # finds: raw


def handle(ctx, trigger, payload):
    with socket.create_connection(("10.0.0.1", 22)) as s:
        s.sendall(b"hi")
    return {"libc": str(CDLL(None))}
