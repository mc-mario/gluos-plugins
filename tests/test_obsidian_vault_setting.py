"""FLW.34: the Obsidian connector's vault folder is a plugin setting (``vault_dir``), and the tool
server that pi starts, whose environment is explicit, gets the settings the tools read.

The repo's real plugin, turned on through the HTTP API with a ``vault_dir``, run the way pi runs it:
the argv and environment ``PiHarnessDriver.command`` builds, the stdio MCP server started with
exactly the environment of the bridge (nothing else of this process), called with JSON-RPC. The
Obsidian install is a stand-in (``GLUEOS_OBSIDIAN_DIR``): an app that only waits, and a command line
that keeps the vault the app was started with and writes the notes it is told to; no real Obsidian
runs, and nothing outside the temporary folder is touched.
"""

import json
import runpy
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos.domain import cmd
from glueos.harness.pi import PiHarnessDriver
from glueos.mcp_tools import list_tools

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "obsidian"
TOOL = "obsidian__write_note"
Client = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]

FAKE_APP = f"#!{sys.executable}\nimport time\ntime.sleep(300)\n"  # started detached, then stopped
FAKE_CLI = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
config = Path(os.environ["HOME"]) / "config" / "obsidian.json"
if not config.exists():
    sys.exit(1)  # no app is running
vault_id = args.pop(0).removeprefix("vault=")
root = Path(json.loads(config.read_text())["vaults"][vault_id]["path"])
command, *rest = args
given = dict(a.split("=", 1) for a in rest if "=" in a)
if command == "vault":
    print(root)
elif command == "append":
    note = root / given["path"]
    if note.exists():
        note.write_text(note.read_text() + given["content"])
        print("Appended to: " + given["path"])
    else:
        print('Error: File "' + given["path"] + '" not found.')
elif command == "create":
    note = root / given["path"]
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(given["content"])
    print("Created: " + given["path"])
"""


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The stand-in Obsidian install, as the operator's environment names it; its app is stopped
    at the end."""
    folder = tmp_path / "obsidian-install"
    folder.mkdir()
    for name, text in (("obsidian", FAKE_APP), ("obsidian-cli", FAKE_CLI)):
        (folder / name).write_text(text)
        (folder / name).chmod(0o755)
    home = tmp_path / "obsidian-home"
    monkeypatch.setenv("GLUEOS_OBSIDIAN_DIR", str(folder))
    monkeypatch.setenv("GLUEOS_OBSIDIAN_HOME", str(home))
    yield home
    runpy.run_path(str(PLUGIN / "handler.py"))["stop"]()
    left = subprocess.run(
        ["pgrep", "-f", f"--user-data-dir={home / 'config'}"], capture_output=True
    )
    assert left.stdout == b"", "the stand-in app was still running after stop()"


@pytest.fixture
async def enabled(
    make_client: Client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[..., Any]]:
    """The repo's plugin installed; ``enabled(config)`` turns it on with that setting."""
    plugins = tmp_path / "plugins"
    shutil.copytree(PLUGIN, plugins / "obsidian")
    monkeypatch.delenv("GLUEOS_USER_PLUGINS_DIR", raising=False)
    async with make_client(GLUEOS_PLUGINS_DIR=str(plugins)) as client:

        async def turn_on(config: dict[str, Any]) -> httpx.Response:
            return await client.post("/api/v1/plugins/obsidian/enable", json={"config": config})

        yield turn_on


def pi_mcp_server(db_path: Path, tmp_path: Path) -> dict[str, Any]:
    """What pi is told to start for the conversation's tools, from the driver."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _, env = PiHarnessDriver(cmd.SCOPE, db_path=db_path).command(
        cwd=work, allowed_tools=[t["name"] for t in list_tools(cmd.SCOPE)]
    )
    return json.loads(env["GLUEOS_PI_BRIDGE"])["mcp"]


def call_through_pi(db_path: Path, tmp_path: Path, tool: str, **args: Any) -> dict[str, Any]:
    """One tool call to the stdio server as pi starts it: its environment is the bridge's alone."""
    mcp = pi_mcp_server(db_path, tmp_path)
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
    ]  # fmt: skip
    ran = subprocess.run(
        [mcp["command"], *mcp["args"]], cwd=mcp["cwd"], env=mcp["env"], timeout=60, check=False,
        input="".join(json.dumps(m) + "\n" for m in messages), capture_output=True, text=True,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stderr
    result = [json.loads(line) for line in ran.stdout.splitlines()][-1]["result"]
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


async def test_a_note_lands_in_the_vault_setting_when_pi_runs_the_tool(
    db_path: Path,
    tmp_path: Path,
    enabled: Callable[..., Any],
    install: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chosen = tmp_path / "somewhere" / "my-vault"
    monkeypatch.setenv("GLUEOS_VAULT_DIR", str(tmp_path / "old-env-vault"))  # the setting wins
    assert (await enabled({"vault_dir": str(chosen)})).status_code == 204

    said = call_through_pi(
        db_path, tmp_path, TOOL, path="Films/Blabla", text="# Blabla\n\nRated 5."
    )

    assert said == {
        "done": "Wrote Films/Blabla.md in your Obsidian vault",
        "path": "Films/Blabla.md",
        "undo": {"tool": "take_back_note", "args": {"path": "Films/Blabla.md"}},
    }
    assert (chosen / "Films" / "Blabla.md").read_text() == "# Blabla\n\nRated 5."
    assert not (tmp_path / "vault").exists()  # nor next to the database
    assert not (tmp_path / "old-env-vault").exists()
    registered = json.loads((install / "config" / "obsidian.json").read_text())["vaults"]
    assert [v["path"] for v in registered.values()] == [str(chosen)]  # the app was told it too


async def test_the_read_tool_finds_it_in_the_same_vault(
    db_path: Path, tmp_path: Path, enabled: Callable[..., Any], install: Path
) -> None:
    chosen = tmp_path / "my-vault"
    assert (await enabled({"vault_dir": str(chosen)})).status_code == 204
    call_through_pi(db_path, tmp_path, TOOL, path="Series/Dark", text="Great")
    again = call_through_pi(db_path, tmp_path, TOOL, path="Series/Dark", text="Still great")
    assert again["done"] == "Added to Series/Dark.md in your Obsidian vault"
    assert (chosen / "Series" / "Dark.md").read_text() == "Great\nStill great"


@pytest.mark.parametrize("config", [{}, {"vault_dir": ""}])
async def test_an_empty_setting_keeps_the_environment_variable_then_the_default(
    db_path: Path,
    tmp_path: Path,
    enabled: Callable[..., Any],
    install: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
) -> None:
    assert (await enabled(config)).status_code == 204
    from_env = tmp_path / "env-vault"
    monkeypatch.setenv("GLUEOS_VAULT_DIR", str(from_env))
    call_through_pi(db_path, tmp_path, TOOL, path="Games/Hades", text="x")
    assert (from_env / "Games" / "Hades.md").is_file()

    monkeypatch.delenv("GLUEOS_VAULT_DIR")  # as the Docker install runs: the default
    call_through_pi(db_path, tmp_path, TOOL, path="Games/Celeste", text="y")
    assert (tmp_path / "vault" / "Games" / "Celeste.md").is_file()  # next to the database


async def test_a_vault_folder_that_is_not_absolute_is_refused(
    enabled: Callable[..., Any],
) -> None:
    refused = await enabled({"vault_dir": "relative/vault"})
    assert refused.status_code == 422


def test_the_policy_settings_and_obsidian_install_reach_the_tool_server(
    db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "GLUEOS_DAILY_CEILING", "GLUEOS_TIMEZONE", "GLUEOS_QUIET_HOURS", "GLUEOS_PROMOTE_AT",
        "GLUEOS_OBSIDIAN_DIR", "GLUEOS_OBSIDIAN_HOME",
    ):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    assert not {"GLUEOS_DAILY_CEILING", "GLUEOS_TIMEZONE"} & set(
        pi_mcp_server(db_path, tmp_path)["env"]
    )

    monkeypatch.setenv("GLUEOS_DAILY_CEILING", "2")
    monkeypatch.setenv("GLUEOS_TIMEZONE", "Europe/Madrid")
    monkeypatch.setenv("GLUEOS_QUIET_HOURS", "23:00-06:30")
    monkeypatch.setenv("GLUEOS_PROMOTE_AT", "3")
    monkeypatch.setenv("GLUEOS_OBSIDIAN_DIR", "/somewhere/obsidian")
    monkeypatch.setenv("GLUEOS_OBSIDIAN_HOME", "/somewhere/state")
    env = pi_mcp_server(db_path, tmp_path)["env"]
    assert (
        env.items()
        >= {
            "GLUEOS_DAILY_CEILING": "2",
            "GLUEOS_TIMEZONE": "Europe/Madrid",
            "GLUEOS_QUIET_HOURS": "23:00-06:30",
            "GLUEOS_PROMOTE_AT": "3",
            "GLUEOS_OBSIDIAN_DIR": "/somewhere/obsidian",
            "GLUEOS_OBSIDIAN_HOME": "/somewhere/state",
        }.items()
    )
