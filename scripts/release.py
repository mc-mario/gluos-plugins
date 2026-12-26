"""Release every plugin whose version has no tag yet, and rewrite index.json on the index branch.

For each: <id>-<version>.tar.gz (the folder as <id>/, the same bytes every time), the tag
<id>-v<version> and a GitHub release carrying it. Then index.json, newest version first, keeping
the versions already listed, is committed alone on the orphan branch ``index``.

    python scripts/release.py [--dry-run] [--repo mc-mario/gluos-plugins]

--dry-run builds the tarballs into dist/ and prints the index; it touches neither git nor GitHub."""

import argparse
import ast
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from plugin_repo import ROOT, git, manifest, plugin_folders, semver

SCHEMA = "gluos-plugins/index@1"
INDEX_BRANCH = "index"
SKIP = {"__pycache__", ".DS_Store"}
LOCAL = {"localhost", "127.0.0.1", "0.0.0.0"}
EXAMPLE = re.compile(r"(^|\.)(example(\.(com|org|net))?|test|invalid|local(host)?)$")


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def tarball(folder: Path, top: str) -> bytes:
    """The folder as ``top/``: entries sorted, dated 0, owned by 0, gzip dated 0."""
    out = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        paths = [p for p in folder.rglob("*") if not SKIP & set(p.relative_to(folder).parts)]
        for path in sorted(paths, key=lambda p: p.relative_to(folder).as_posix()):
            info = tarfile.TarInfo(f"{top}/{path.relative_to(folder).as_posix()}")
            info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
            if path.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                data = path.read_bytes()
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def hosts(source: str) -> list[str]:
    """Hostnames of the http(s) addresses written as string literals in a handler."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for host in re.findall(r"https?://([A-Za-z0-9.-]+)", node.value):
                host = host.lower().rstrip(".")
                if "." in host and host not in LOCAL and not EXAMPLE.search(host):
                    found.add(host)
    return sorted(found)


def self_hosted(body: dict[str, Any]) -> bool:
    """The owner gives the service's address: a setting named ...url or ...base_url."""
    names = body.get("config_schema", {}).get("properties", {})
    return any(name.lower().endswith("url") for name in names)


def notes(folder: Path, version: str) -> list[str]:
    changes = folder / "CHANGES.md"
    if not changes.exists():
        return []
    found, inside = [], False
    for line in changes.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            inside = line[3:].split()[:1] == [version]
        elif inside and re.match(r"\s*[-*] ", line):
            found.append(re.sub(r"^\s*[-*] ", "", line).strip())
    return found


def version_entry(
    folder: Path, data: bytes, url: str, api_url: str | None, published_at: str
) -> dict[str, Any]:
    body = manifest(folder)
    handler = folder / "handler.py"
    requires = body.get("requires", {})
    return {
        "version": body["version"],
        "published_at": published_at,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "url": url,
        "api_url": api_url,
        "requires": {"gluos": requires.get("gluos"), "python": requires.get("python", [])},
        "capabilities": body.get("capabilities", []),
        "hosts": hosts(handler.read_text(encoding="utf-8")) if handler.exists() else [],
        "self_hosted": self_hosted(body),
        "notes": notes(folder, body["version"]),
    }


def plugin_entry(body: dict[str, Any], versions: list[dict[str, Any]]) -> dict[str, Any]:
    entry = {"id": body["id"], "name": body["name"], "description": body.get("description", "")}
    entry |= {key: body[key] for key in ("category", "icon") if key in body}
    return entry | {"versions": versions}


def merge(
    index: dict[str, Any] | None,
    released: list[tuple[dict[str, Any], dict[str, Any]]],
    generated_at: str,
) -> dict[str, Any]:
    """``index`` with each (manifest, version entry) added, newest version first per plugin."""
    plugins = {p["id"]: p for p in (index or {}).get("plugins", [])}
    for body, version in released:
        kept = [
            v for v in plugins.get(body["id"], {}).get("versions", [])
            if v["version"] != version["version"]
        ]  # fmt: skip
        versions = sorted([version, *kept], key=lambda v: semver(v["version"]), reverse=True)
        plugins[body["id"]] = plugin_entry(body, versions)
    return {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "plugins": [plugins[key] for key in sorted(plugins)],
    }


def published_index() -> dict[str, Any] | None:
    try:
        return json.loads(git("show", f"origin/{INDEX_BRANCH}:index.json"))
    except subprocess.CalledProcessError:
        return None


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def publish(tag: str, path: Path, body: dict[str, Any], repo: str) -> dict[str, Any]:
    git("tag", tag)
    git("push", "origin", f"refs/tags/{tag}")
    title = f"{body['name']} {body['version']}"
    lines = notes(path.parent, body["version"])
    text = "\n".join(f"- {line}" for line in lines) or title
    gh("release", "create", tag, str(path), "--repo", repo, "--title", title, "--notes", text)
    return json.loads(gh("api", f"repos/{repo}/releases/tags/{tag}"))


def commit_index(index: dict[str, Any]) -> None:
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=ROOT, check=True, capture_output=True,
        input=json.dumps(index, indent=2, ensure_ascii=False) + "\n", text=True,
    ).stdout.strip()  # fmt: skip
    tree = subprocess.run(
        ["git", "mktree"], cwd=ROOT, check=True, capture_output=True,
        input=f"100644 blob {blob}\tindex.json\n", text=True,
    ).stdout.strip()  # fmt: skip
    try:
        parent = ["-p", git("rev-parse", f"origin/{INDEX_BRANCH}")]
    except subprocess.CalledProcessError:
        parent = []
    commit = git("commit-tree", tree, *parent, "-m", f"index: {index['generated_at']}")
    git("push", "origin", f"{commit}:refs/heads/{INDEX_BRANCH}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "mc-mario/gluos-plugins")
    )
    args = parser.parse_args()
    tags = set(git("tag", "--list").splitlines())
    index = published_index()
    listed = {
        (p["id"], v["version"]) for p in (index or {}).get("plugins", []) for v in p["versions"]
    }
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    released = []
    for folder in plugin_folders():
        body = manifest(folder)
        name, tag = f"{body['id']}-{body['version']}.tar.gz", f"{body['id']}-v{body['version']}"
        if (body["id"], body["version"]) in listed or (tag in tags and args.dry_run):
            continue
        data = tarball(folder, body["id"])
        (dist / name).write_bytes(data)
        url = f"https://github.com/{args.repo}/releases/download/{tag}/{name}"
        api_url, published_at = None, now()
        if not args.dry_run:
            # A tag without its index entry is a run that stopped before the index: list it now.
            release = (
                json.loads(gh("api", f"repos/{args.repo}/releases/tags/{tag}"))
                if tag in tags
                else publish(tag, dist / name, body, args.repo)
            )
            asset = next(a for a in release["assets"] if a["name"] == name)
            url, api_url = asset["browser_download_url"], asset["url"]
            published_at = release["published_at"]
        released.append((body, version_entry(folder, data, url, api_url, published_at)))
    if not released:
        print("nothing to release", file=sys.stderr)
        return 0
    index = merge(index, released, now())
    if args.dry_run:
        print(json.dumps(index, indent=2, ensure_ascii=False))
    else:
        commit_index(index)
    names = ", ".join(f"{body['id']} {version['version']}" for body, version in released)
    print(f"released {names}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
