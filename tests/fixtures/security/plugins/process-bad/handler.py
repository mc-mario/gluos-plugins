import os
import subprocess  # finds: process
from multiprocessing import Pool  # finds: process


def handle(ctx, trigger, payload):
    os.system("ls -la")  # finds: process
    os.execv("/bin/sh", ["sh"])  # finds: process
    return {"out": subprocess.run(["ls"], capture_output=True).stdout, "pool": Pool}
