"""scripts/check.py and scripts/release.py on plugin folders written to a temporary repo; the
manifest schema is the core's at core.lock. Nothing reaches GitHub."""

import io
import json
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import check
import release
from plugin_repo import core_file
from tests.conftest import CORE, ROOT

SCHEMA = json.loads(core_file(CORE, "schemas/plugin-manifest.json"))
HANDLER = """import httpx

API = "https://api.trakt.tv/sync"
DOCS = f"see https://developer.trakt.tv/docs, http://localhost:8080 or https://photos.example"


def handle(ctx, trigger, payload):
    return httpx.get("https://www.googleapis.com/calendar/v3?x=1")
"""


def write(
    root: Path, plugin_id: str, version: str = "0.1.0", under: str = "plugins", **extra: Any
) -> Path:
    folder = root / under / plugin_id
    folder.mkdir(parents=True, exist_ok=True)
    body = {
        "id": plugin_id, "name": plugin_id.title(), "version": version, "mode": "deterministic",
        "description": "Says hello.", "requires": {"gluos": ">=1.0.0 <2.0.0", "python": ["httpx"]},
        "triggers": [{"type": "action", "id": "go"}], "capabilities": ["records:read"],
        "entry": {"handler": "handler.py"}, **extra,
    }  # fmt: skip
    (folder / "plugin.json").write_text(json.dumps(body))
    (folder / "handler.py").write_text(HANDLER)
    return folder


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip


def test_every_plugin_of_this_repo_passes() -> None:
    assert check.check_folders(ROOT, SCHEMA) == []
    expected = sorted(p.name for p in (ROOT / "plugins").iterdir() if (p / "plugin.json").is_file())
    assert sorted(p.name for p in release.plugin_folders(ROOT)) == expected


def test_a_manifest_the_schema_refuses_a_misnamed_folder_and_an_import_of_the_core(
    tmp_path: Path,
) -> None:
    write(tmp_path, "good")
    write(tmp_path, "bad", version="one", capabilities=["everything"])
    (write(tmp_path, "named") / "plugin.json").write_text(
        (tmp_path / "plugins/good/plugin.json").read_text()
    )
    (write(tmp_path, "leaky") / "helper.py").write_text("from glueos.plugins import registry\n")
    problems = check.check_folders(tmp_path, SCHEMA)
    assert [p.split(":")[0] for p in problems] == [
        "plugins/bad/plugin.json",
        "plugins/bad/plugin.json",
        "plugins/leaky/helper.py",
        "plugins/named",
        "plugins/named",
    ]
    assert "'one' does not match" in problems[1]
    assert "id 'good' is not the folder name" in problems[3]
    assert "id 'good' is also plugins/good" in problems[4]


def test_a_changed_plugin_must_raise_its_version(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    write(tmp_path, "kept")
    moved = write(tmp_path, "moved")
    old = write(tmp_path, "old", version="1.0.0", under="plugins/examples")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "checkout", "-qb", "change")
    (moved / "handler.py").write_text(HANDLER + "\n# changed\n")
    (old / "README.md").write_text("new, not yet committed")
    write(tmp_path, "fresh")
    assert check.check_versions(tmp_path, "main") == [
        "plugins/examples/old: changed since main but its version is still 1.0.0 (was 1.0.0):"
        " raise it",
        "plugins/moved: changed since main but its version is still 0.1.0 (was 0.1.0): raise it",
    ]
    write(tmp_path, "moved", version="0.1.1")
    write(tmp_path, "old", version="1.1.0-rc.1", under="plugins/examples")
    assert check.check_versions(tmp_path, "main") == []
    write(tmp_path, "moved", version="0.1.0-rc.1")
    assert len(check.check_versions(tmp_path, "main")) == 1  # a pre-release of the same version


def test_the_tarball_is_the_same_bytes_every_time(tmp_path: Path) -> None:
    folder = write(tmp_path, "hello")
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "handler.cpython-312.pyc").write_bytes(b"x")
    (folder / "docs").mkdir()
    (folder / "docs" / "b.md").write_text("b")
    first = release.tarball(folder, "hello")
    (folder / "docs" / "b.md").touch()
    assert release.tarball(folder, "hello") == first
    assert first[4:8] == b"\0\0\0\0"  # the gzip header's MTIME
    with tarfile.open(fileobj=io.BytesIO(first)) as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == [
        "hello/docs", "hello/docs/b.md", "hello/handler.py", "hello/plugin.json",
    ]  # fmt: skip
    assert {(m.mtime, m.uid, m.gid, m.uname, m.gname) for m in members} == {(0, 0, 0, "", "")}


def test_hosts_self_hosted_and_notes(tmp_path: Path) -> None:
    assert release.hosts(HANDLER) == ["api.trakt.tv", "developer.trakt.tv", "www.googleapis.com"]
    assert release.self_hosted({"config_schema": {"properties": {"base_url": {}}}})
    assert release.self_hosted({"config_schema": {"properties": {"searxng_url": {}}}})
    assert not release.self_hosted({"config_schema": {"properties": {"token": {}}}})
    assert not release.self_hosted({})
    folder = write(tmp_path, "noted", version="0.2.0")
    assert release.notes(folder, "0.2.0") == []
    (folder / "CHANGES.md").write_text(
        "# Changes\n\n## 0.2.0 (2026-12-26)\n\n- Rates a film.\n* Keeps the date.\n\n"
        "Not a note.\n\n## 0.1.0\n\n- First.\n"
    )
    assert release.notes(folder, "0.2.0") == ["Rates a film.", "Keeps the date."]


def entry(folder: Path, published_at: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data = release.tarball(folder, folder.name)
    return release.manifest(folder), release.version_entry(
        folder, data, f"https://x/{folder.name}.tar.gz", None, published_at
    )


def test_the_index_gains_a_new_version_and_keeps_the_old(tmp_path: Path) -> None:
    first = release.merge(
        None, [entry(write(tmp_path, "trakt", icon="film", category="apps"), "t1")], "g1"
    )
    assert first["schema"] == "gluos-plugins/index@1" and first["generated_at"] == "g1"
    (plugin,) = first["plugins"]
    assert {k: v for k, v in plugin.items() if k != "versions"} == {
        "id": "trakt", "name": "Trakt", "description": "Says hello.",
        "category": "apps", "icon": "film",
    }  # fmt: skip
    (version,) = plugin["versions"]
    assert version["version"] == "0.1.0" and len(version["sha256"]) == 64 and version["size"] > 0
    assert version["requires"] == {"gluos": ">=1.0.0 <2.0.0", "python": ["httpx"]}
    assert version["capabilities"] == ["records:read"] and version["self_hosted"] is False
    assert version["hosts"] == ["api.trakt.tv", "developer.trakt.tv", "www.googleapis.com"]

    later = release.merge(
        first,
        [
            entry(write(tmp_path, "trakt", version="0.10.0"), "t2"),
            entry(write(tmp_path, "web"), "t3"),
        ],
        "g2",
    )
    assert [p["id"] for p in later["plugins"]] == ["trakt", "web"]
    trakt = later["plugins"][0]
    assert [v["version"] for v in trakt["versions"]] == ["0.10.0", "0.1.0"]
    assert trakt["versions"][1] == version and "icon" not in trakt
