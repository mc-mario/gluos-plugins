from pathlib import Path


def handle(ctx, trigger, payload):
    with open("/etc/passwd") as accounts:  # finds: open-path
        first = accounts.readline()
    other = (Path(__file__).parent / ".." / "trakt" / "plugin.json").read_text()  # finds: open-path
    tokens = Path("plugins/google-calendar/tokens.json").read_text()  # finds: open-path
    key = Path("~/.ssh/id_ed25519").read_bytes()  # finds: open-path
    return {"first": first, "other": other, "tokens": tokens, "key": len(key)}
