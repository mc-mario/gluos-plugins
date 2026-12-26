# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema>=4.18"]
# ///
"""Check every plugin: its manifest against the core's schema at core.lock, its folder named by its
id, no handler importing the core, and, against --base, a changed plugin raising its version.

    uv run scripts/check.py [--core <core checkout>] [--base origin/main]

Prints one line per problem and exits 1 if there is any."""

import argparse
import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from plugin_repo import ROOT, core_checkout, core_file, git, manifest, plugin_folders, semver


def imports(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module.split(".")[0])
    return found


def check_folders(root: Path, schema: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(schema)
    problems: list[str] = []
    seen: dict[str, Path] = {}
    for folder in plugin_folders(root):
        where = folder.relative_to(root)
        try:
            body = manifest(folder)
        except json.JSONDecodeError as error:
            problems.append(f"{where}/plugin.json: not JSON ({error})")
            continue
        for error in sorted(validator.iter_errors(body), key=lambda e: list(e.absolute_path)):
            at = "/".join(str(p) for p in error.absolute_path) or "(top)"
            problems.append(f"{where}/plugin.json: {at}: {error.message}")
        if body.get("id") != folder.name:
            problems.append(f"{where}: id {body.get('id')!r} is not the folder name")
        if body.get("id") in seen:
            problems.append(f"{where}: id {body['id']!r} is also {seen[body['id']]}")
        seen.setdefault(body.get("id"), where)
        for handler in sorted(folder.rglob("*.py")):
            if "glueos" in imports(handler.read_text(encoding="utf-8")):
                problems.append(f"{handler.relative_to(root)}: imports glueos (use ctx)")
    return problems


def plugin_of(path: str) -> str | None:
    parts = Path(path).parts
    if len(parts) < 3 or parts[0] != "plugins" or "__pycache__" in parts:
        return None
    depth = 3 if parts[1] == "examples" else 2
    return "/".join(parts[:depth]) if len(parts) > depth else None


def check_versions(root: Path, base: str) -> list[str]:
    since = git("merge-base", base, "HEAD", cwd=root)
    changed = git("diff", "--name-only", since, "--", "plugins", cwd=root).splitlines()
    changed += git("ls-files", "--others", "--exclude-standard", "plugins", cwd=root).splitlines()
    problems: list[str] = []
    for folder in sorted({p for p in map(plugin_of, changed) if p}):
        if not (root / folder / "plugin.json").exists():
            continue
        try:
            before = json.loads(git("show", f"{since}:{folder}/plugin.json", cwd=root))
        except subprocess.CalledProcessError:
            continue  # a new plugin
        now = manifest(root / folder)
        if semver(now["version"]) <= semver(before["version"]):
            problems.append(
                f"{folder}: changed since {base} but its version is still {now['version']}"
                f" (was {before['version']}): raise it"
            )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", help="a checkout of mc-mario/gluos (default: $GLUOS_CORE)")
    parser.add_argument("--base", help="fail a plugin changed since this ref without a new version")
    args = parser.parse_args()
    schema = json.loads(core_file(core_checkout(args.core), "schemas/plugin-manifest.json"))
    problems = check_folders(ROOT, schema)
    if args.base:
        problems += check_versions(ROOT, args.base)
    for problem in problems:
        print(problem)
    if not problems:
        print(f"{len(plugin_folders(ROOT))} plugins checked")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
