"""The core keeps a copy of each manifest its plugins.lock pins as a vector of its manifest schema
(#292): ``<core>/schemas/vectors/plugin-manifest/valid/<id>.json`` equals ``plugin.json`` at the
release the lock pins (tag ``<id>-v<version>``), and the lock says which plugins are examples as
the folders here do. Raising the lock in the core means copying the new manifests over them."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import CORE

ROOT = Path(__file__).resolve().parents[1]
VECTORS = CORE / "schemas" / "vectors" / "plugin-manifest" / "valid"
PINNED = json.loads((CORE / "plugins.lock").read_text(encoding="utf-8"))["plugins"]


@pytest.mark.parametrize("entry", PINNED, ids=lambda e: e["id"])
def test_the_core_has_the_pinned_manifest_as_a_vector(entry: dict[str, Any]) -> None:
    folder = f"plugins/examples/{entry['id']}" if entry["example"] else f"plugins/{entry['id']}"
    tag = f"{entry['id']}-v{entry['version']}"
    released = subprocess.run(
        ["git", "show", f"{tag}:{folder}/plugin.json"], cwd=ROOT, capture_output=True, text=True
    )
    assert released.returncode == 0, f"no tag {tag} here: fetch the tags"
    vector = VECTORS / f"{entry['id']}.json"
    assert vector.is_file() and json.loads(vector.read_text(encoding="utf-8")) == json.loads(
        released.stdout
    ), f"copy {folder}/plugin.json at {tag} over {vector}"


@pytest.mark.parametrize("entry", PINNED, ids=lambda e: e["id"])
def test_the_lock_marks_the_examples_as_here(entry: dict[str, Any]) -> None:
    assert entry["example"] is (ROOT / "plugins" / "examples" / entry["id"]).is_dir()
