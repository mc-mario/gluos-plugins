from pathlib import Path


def handle(ctx, trigger, payload):
    own = (Path(__file__).parent / "data.json").read_text(encoding="utf-8")
    with open(Path(__file__).with_name("words.txt")) as words:
        return {"own": own, "words": words.read(), "mine": Path("plugins/open-path-ok/x").name}
