"""What check.py and release.py share: the repo's plugin folders and the core named in core.lock."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CORE_URL = "https://github.com/mc-mario/gluos.git"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "gluos-plugins" / "core"


def plugin_folders(root: Path = ROOT) -> list[Path]:
    plugins = root / "plugins"
    return sorted(p.parent for p in plugins.glob("*/plugin.json")) + sorted(
        p.parent for p in (plugins / "examples").glob("*/plugin.json")
    )


def manifest(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "plugin.json").read_text(encoding="utf-8"))


def semver(version: str) -> tuple[int, int, int, int, str]:
    """Sortable: a pre-release (1.0.0-rc.1) comes before its release (1.0.0)."""
    core, _, pre = version.split("+")[0].partition("-")
    major, minor, patch = (int(n) for n in core.split("."))
    return (major, minor, patch, 0 if pre else 1, pre)


def git(*args: str, cwd: Path = ROOT) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def core_lock(root: Path = ROOT) -> str:
    return (root / "core.lock").read_text(encoding="utf-8").strip()


def core_checkout(given: str | None) -> Path:
    """A clone of the core holding core.lock: --core, else $GLUOS_CORE, else a cached clone."""
    if given or os.environ.get("GLUOS_CORE"):
        return Path(given or os.environ["GLUOS_CORE"]).resolve()
    if not (CACHE / ".git").exists():
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "-q", "--filter=blob:none", CORE_URL, str(CACHE)], check=True
        )
    return CACHE


def core_file(core: Path, path: str, root: Path = ROOT) -> str:
    """``path`` as it is at core.lock, whatever the checkout has checked out."""
    ref = core_lock(root)
    try:
        return git("show", f"{ref}:{path}", cwd=core)
    except subprocess.CalledProcessError:
        git("fetch", "-q", "origin", ref, cwd=core)
        return git("show", f"{ref}:{path}", cwd=core)
