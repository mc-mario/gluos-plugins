"""One assistant tool: write a Markdown note in the owner's folder, or add to its end. No model
calls.

The folder is the owner's (an Obsidian vault is one). A path the model picks must stay inside it:
relative, no ``..``, no hidden part (``.obsidian``, ``.git``), ``.md`` added if missing, and once symlinks
are resolved still under the folder. Nothing is written unless ``ctx.gate`` allows ``note_write``.
The answer carries ``done``, the one sentence the note shows for what was done.
"""

from pathlib import Path, PurePosixPath

CLASS = "note_write"


def handle(ctx, trigger, payload):
    root = Path(ctx.config["folder"])
    if not root.is_dir():
        raise RuntimeError("The notes folder in this connector's settings does not exist")
    rel, problem = _relative(payload["path"])
    if problem:
        return {"done": f"Didn't write {payload['path']}: {problem}", "path": None}
    target = (root / rel).resolve()
    if not target.is_relative_to(root.resolve()):
        return {"done": f"Didn't write {rel}: it leads outside your notes folder", "path": None}
    verdict = ctx.gate(CLASS).verdict
    if verdict != "allow":
        why = "is turned off" if verdict == "deny" else "asks first"
        return {"done": f"Didn't write {rel}: Note write {why} in Autonomy", "path": None}
    text = payload["text"].rstrip("\n") + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        ends = target.read_text(encoding="utf-8").endswith("\n")
        with target.open("a", encoding="utf-8") as note:
            note.write(("\n" if ends else "\n\n") + text)
        return {"done": f"Added to {rel} in your notes folder", "path": str(rel)}
    with target.open("x", encoding="utf-8") as note:
        note.write(text)
    return {"done": f"Wrote {rel} in your notes folder", "path": str(rel)}


def _relative(path):
    """The path inside the folder, or the reason it is refused, in plain words."""
    rel = PurePosixPath(path.replace("\\", "/"))
    if not rel.parts or rel.is_absolute() or ":" in rel.parts[0]:
        return None, "only places inside your notes folder are allowed"
    if any(part in ("", "..") or part.startswith(".") for part in rel.parts):
        return None, "only places inside your notes folder are allowed"
    if rel.suffix.lower() != ".md":
        rel = rel.with_name(rel.name + ".md")
    return rel, None
