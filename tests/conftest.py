"""The plugins' tests run inside the core named by core.lock, with its fixtures:

    uv run --project <core>/server pytest tests/

The core is the checkout whose ``glueos`` the interpreter imports (or ``$GLUOS_CORE``). Its
``server/tests`` joins this folder in the ``tests`` package, so ``from tests.test_capture_run import
...`` reaches the core's helpers while ``tests.<this repo's file>`` finds the file here first, and
its conftest's fixtures and helpers are this conftest's too. The tests read ``plugins/`` here."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.find_spec("glueos")
if not os.environ.get("GLUOS_CORE") and not (_spec and _spec.origin):
    raise RuntimeError("run with the core's environment: uv run --project <core>/server pytest")
CORE = Path(os.environ.get("GLUOS_CORE") or Path(_spec.origin).parents[2]).resolve()  # type: ignore[union-attr]
if str(CORE / "server") not in sys.path:
    sys.path.append(str(CORE / "server"))

_NAME = "gluos_core_conftest"
if _NAME not in sys.modules:  # this file is also imported as tests.conftest: load the core's once
    _core_spec = importlib.util.spec_from_file_location(_NAME, CORE / "server/tests/conftest.py")
    assert _core_spec and _core_spec.loader
    sys.modules[_NAME] = importlib.util.module_from_spec(_core_spec)
    _core_spec.loader.exec_module(sys.modules[_NAME])
globals().update({k: v for k, v in vars(sys.modules[_NAME]).items() if not k.startswith("__")})


def pytest_report_header() -> str:
    lock = (ROOT / "core.lock").read_text().strip()
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=CORE, capture_output=True, text=True
    ).stdout.strip()
    at = (
        "at core.lock"
        if head.startswith(lock) or lock.startswith(head or "-")
        else "NOT at core.lock"
    )
    return f"gluos core: {CORE} ({head[:9] or 'unknown'}, {at} {lock[:9]})"
