# /// script
# requires-python = ">=3.11"
# dependencies = ["jsonschema>=4.18"]
# ///
"""Check every plugin: its manifest against the core's schema at core.lock, its folder named by its
id, no handler importing the core, the security checks of security.py on its Python files and its
own mark, and, against --base, a changed plugin raising its version.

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
from security import check_plugin

# What a shipped plugin may do that a security check finds, each with its reason. The manifest
# schema (the core's schemas/plugin-manifest.json) has no field for a plugin to declare it, so the
# exceptions live here, where a change to them is a reviewed change to this repo.
ALLOWED: dict[str, dict[str, str]] = {
    "obsidian": {
        "environ": "PATH to find Obsidian, the GLUEOS_OBSIDIAN_* / GLUEOS_VAULT_DIR / GLUEOS_DB"
        " fallbacks of an install that set them before the vault_dir setting, and /proc/<pid> to"
        " stop only the Obsidian it started",
        "process": "it is a front end of Obsidian's own command line: it starts, signals and"
        " stops its own headless Obsidian (subprocess, os.kill)",
    },
}
# A host a plugin calls that its manifest does not name (a manifest names one in its oauth
# addresses or a setting's default), with the reason.
ALLOWED_HOSTS: dict[str, dict[str, str]] = {
    "gemini-live": {"generativelanguage.googleapis.com": "the Gemini Live API it talks through"},
    "trakt": {"api.trakt.tv": "Trakt's API, the service the plugin is for"},
    "weather-daily": {
        "api.open-meteo.com": "Open-Meteo, where the forecast comes from",
        "geocoding-api.open-meteo.com": "Open-Meteo's place search, to find the place by name",
    },
}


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


def check_security(
    root: Path,
    allowed: dict[str, dict[str, str]] = ALLOWED,
    allowed_hosts: dict[str, dict[str, str]] = ALLOWED_HOSTS,
) -> list[str]:
    """Each finding of security.py no exception above covers, and each exception nothing needs."""
    problems: list[str] = []
    for folder in plugin_folders(root):
        plugin_id = folder.name
        rules, hosts = allowed.get(plugin_id, {}), allowed_hosts.get(plugin_id, {})
        try:
            findings = check_plugin(folder, plugin_id, (folder / "plugin.json").read_text("utf-8"))
        except SyntaxError as error:
            where = Path(error.filename or folder).relative_to(root)
            problems.append(f"{where}: not Python ({error.msg})")
            continue
        used: set[str] = set()
        for finding in findings:
            key = finding.detail if finding.rule == "network" else finding.rule
            if key in (hosts if finding.rule == "network" else rules):
                used.add(key)
            else:
                problems.append(finding.text(root))
        where = folder.relative_to(root)
        for key in sorted((set(rules) | set(hosts)) - used):
            what = "the host" if key in hosts else "the rule"
            problems.append(f"{where}: check.py allows {what} {key} but nothing needs it: drop it")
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
    problems = check_folders(ROOT, schema) + check_security(ROOT)
    if args.base:
        problems += check_versions(ROOT, args.base)
    for problem in problems:
        print(problem)
    if not problems:
        print(f"{len(plugin_folders(ROOT))} plugins checked")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
