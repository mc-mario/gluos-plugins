"""USE.2: plugins/obsidian gives the assistant ``obsidian__write_note``, which keeps a vault of its
own through Obsidian's command line. USE.4: and ``obsidian__search`` and ``obsidian__read``, which
look in it and change nothing.

The repo's real plugin, turned on through the HTTP API, called through the stdio MCP ``handle``,
against the real Obsidian app and its real ``obsidian-cli``. Nothing here touches an Obsidian the
developer runs: the app the connector starts gets a configuration folder and a vault under a
temporary folder (``GLUEOS_OBSIDIAN_HOME``, ``GLUEOS_VAULT_DIR``), one start for the whole session,
stopped at its end. Tests that need the app are skipped, with the reason, where Obsidian is not
installed; the refusals, which never reach it, run everywhere.
"""

import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest

from glueos import db
from glueos.domain import capture, cmd
from glueos.harness import HarnessResult, report_tool
from glueos.mcp_tools import Scope, call_tool, list_tools, stdio
from glueos.plugins import registry, runtime
from glueos.policy import load_policy

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "obsidian"
ID, TOOL, CLASS = "obsidian", "obsidian__write_note", "obsidian_write"
SEARCH, READ = "obsidian__search", "obsidian__read"
BACK = "take_back_note"  # undo_only: core's Undo on the note's line calls it (PLG.64)
OUTSIDE = ["../outside.md", "/etc/passwd", "Films/../../x.md", ".obsidian/app.md", "C:/x.md"]
INSTALL = Path(os.environ.get("GLUEOS_OBSIDIAN_DIR") or "/opt/obsidian")
NOT_INSTALLED = (
    f"Obsidian is not installed in {INSTALL} (obsidian and obsidian-cli; GLUEOS_OBSIDIAN_DIR "
    "names another folder): these tests run the real app and its command line"
)
Client = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


class Obsidian(NamedTuple):
    home: Path  # the configuration of the app these tests start
    vault: Path

    def cli(self, *args: str) -> str:
        """Obsidian's command line, asked directly: what the app itself knows."""
        env = {"HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.home / "run")}
        ran = subprocess.run(
            [INSTALL / "obsidian-cli", *args], env=env, capture_output=True, text=True, timeout=15
        )
        return ran.stdout

    def pid(self) -> str:
        return (self.home / "pid").read_text()

    def notes(self, folder: str) -> dict[str, str]:
        root = self.vault / folder
        return {str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()}


def running(home: Path) -> list[str]:
    """Process ids of any app started with ``home`` as its configuration (the app itself, not
    the helper processes it starts, which carry ``--type=``)."""
    mark = f"--user-data-dir={home / 'config'}".encode()
    found = []
    for process in Path("/proc").iterdir():
        try:
            args = (process / "cmdline").read_bytes().split(b"\0") if process.name.isdigit() else []
        except OSError:  # it ended meanwhile
            continue
        if mark in args and not any(a.startswith(b"--type=") for a in args):
            found.append(process.name)
    return found


@pytest.fixture(scope="session")
def session_obsidian() -> Iterator[Obsidian]:
    """Where the one app of this session lives. The first tool call starts it (the connector's
    own doing); the end of the session stops it and checks nothing is left running."""
    if not all(os.access(INSTALL / name, os.X_OK) for name in ("obsidian", "obsidian-cli")):
        pytest.skip(NOT_INSTALLED)
    # short on purpose: the command line's socket path must fit in 108 bytes
    home = Path(tempfile.mkdtemp(prefix="glueos-obsidian-test-", dir="/tmp")).resolve()
    obsidian = Obsidian(home / "state", home / "vault")
    try:
        yield obsidian
    finally:
        env = {"GLUEOS_OBSIDIAN_HOME": str(obsidian.home), "GLUEOS_VAULT_DIR": str(obsidian.vault)}
        with pytest.MonkeyPatch.context() as patch:
            for name, value in env.items():
                patch.setenv(name, value)
            runpy.run_path(str(PLUGIN / "handler.py"))["stop"]()
        left = running(obsidian.home)
        shutil.rmtree(home, ignore_errors=True)
        assert left == [], "the connector's Obsidian was still running after stop()"


@pytest.fixture
def obsidian(session_obsidian: Obsidian, monkeypatch: pytest.MonkeyPatch) -> Obsidian:
    monkeypatch.setenv("GLUEOS_OBSIDIAN_HOME", str(session_obsidian.home))
    monkeypatch.setenv("GLUEOS_VAULT_DIR", str(session_obsidian.vault))
    return session_obsidian


@pytest.fixture
def offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Obsidian:
    """A vault and a configuration no app is ever started for: the refusals need none."""
    monkeypatch.setenv("GLUEOS_OBSIDIAN_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GLUEOS_VAULT_DIR", str(tmp_path / "vault"))
    return Obsidian(tmp_path / "state", tmp_path / "vault")


@pytest.fixture
async def api(make_client: Client, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    """The app with the repo's plugin installed and turned on, as the owner does in Settings."""
    plugins = tmp_path / "plugins"
    shutil.copytree(PLUGIN, plugins / ID)
    async with make_client(GLUEOS_PLUGINS_DIR=str(plugins)) as client:
        assert (await client.post(f"/api/v1/plugins/{ID}/enable")).status_code == 204
        yield client


def call(conn: sqlite3.Connection, **args: Any) -> tuple[bool, Any]:
    return use(conn, TOOL, **args)


def use(conn: sqlite3.Connection, tool: str, **args: Any) -> tuple[bool, Any]:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return answer["result"]["isError"], (text if answer["result"]["isError"] else json.loads(text))


# First in the file on purpose: it is the session's first use of the vault.
async def test_first_use_makes_the_vault_and_registers_it_with_obsidian(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    assert not obsidian.vault.exists(), "run this test first: it proves the first use"
    assert not obsidian.home.exists() and running(obsidian.home) == []
    gate = (await api.get(f"/api/v1/autonomy/{CLASS}")).json()["gate"]
    assert gate["verdict"] == "allow"  # turning the plugin on trusts its class (FLW.6)

    assert call(conn, path="First/Hello", text="# Hello") == (
        False,
        {
            "done": "Wrote First/Hello.md in your Obsidian vault",
            "path": "First/Hello.md",
            "undo": {"tool": BACK, "args": {"path": "First/Hello.md"}},
        },
    )

    assert obsidian.notes("First") == {"Hello.md": "# Hello"}
    settings = json.loads((obsidian.home / "config" / "obsidian.json").read_text())
    (registered,) = settings["vaults"].values()
    assert registered["path"] == str(obsidian.vault) and settings["cli"] is True
    assert obsidian.cli("vaults", "verbose").split() == ["vault", str(obsidian.vault)]
    assert len(running(obsidian.home)) == 1
    assert (obsidian.vault / ".obsidian").is_dir()  # Obsidian opened it as a vault


async def test_writes_a_new_note_then_adds_to_its_end_with_the_same_app(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    assert call(conn, path="Films/Blabla", text="# Blabla\n\nRated 5.\n")[1] == {
        "done": "Wrote Films/Blabla.md in your Obsidian vault",
        "path": "Films/Blabla.md",
        "undo": {"tool": BACK, "args": {"path": "Films/Blabla.md"}},
    }
    app = obsidian.pid()
    assert call(conn, path="Films/Blabla.md", text="A longer review.\n\n") == (
        False,
        {
            "done": "Added to Films/Blabla.md in your Obsidian vault",
            "path": "Films/Blabla.md",
            "undo": {
                "tool": BACK,
                "args": {"path": "Films/Blabla.md", "added": "A longer review."},
            },
        },
    )
    assert obsidian.notes("Films") == {"Blabla.md": "# Blabla\n\nRated 5.\n\nA longer review."}
    assert obsidian.cli(f"vault={obsidian.vault.name}", "read", "path=Films/Blabla.md") == (
        "# Blabla\n\nRated 5.\n\nA longer review.\n"
    )  # Obsidian knows the note: it wrote it
    assert obsidian.pid() == app and running(obsidian.home) == [app]  # started once, reused


async def test_keeps_backslashes_tabs_and_other_alphabets_as_written(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    text = "$\\theta \\times \\nabla$ in C:\\new\\table, a\ttab, \\\\n and 日本 'ñ' \"é\" = $HOME"
    assert call(conn, path="Odd/Dr. Strangelove", text=text)[1]["path"] == "Odd/Dr. Strangelove.md"
    assert call(conn, path="Odd/Dr. Strangelove", text="\\now more")[1]["done"].startswith("Added")
    assert obsidian.notes("Odd") == {"Dr. Strangelove.md": text + "\n\n\\now more"}


async def test_an_app_that_was_killed_is_started_again_on_the_next_call(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    assert call(conn, path="Again/One", text="one")[1]["path"] == "Again/One.md"
    os.killpg(int(obsidian.pid()), 9)  # leaves its lock files and its socket behind
    assert call(conn, path="Again/Two", text="two")[1] == {
        "done": "Wrote Again/Two.md in your Obsidian vault",
        "path": "Again/Two.md",
        "undo": {"tool": BACK, "args": {"path": "Again/Two.md"}},
    }
    assert obsidian.notes("Again") == {"One.md": "one", "Two.md": "two"}
    assert running(obsidian.home) == [obsidian.pid()]


async def test_refuses_a_symlink_that_leads_out_of_the_vault(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian, tmp_path: Path
) -> None:
    assert call(conn, path="Links/Inside", text="x")[1]["path"] == "Links/Inside.md"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (obsidian.vault / "Links" / "Out").symlink_to(outside, target_is_directory=True)
    assert call(conn, path="Links/Out/x.md", text="x") == (
        False,
        {"done": "Didn't write Links/Out/x.md: it leads outside your Obsidian vault", "path": None},
    )
    assert list(outside.iterdir()) == []
    (outside / "x.md").write_text("private")
    assert use(conn, READ, path="Links/Out/x.md")[1] == {
        "done": "Didn't read Links/Out/x.md: it leads outside your Obsidian vault",
        "path": None,
    }
    assert use(conn, SEARCH, query="private", folder="Links/Out")[1] == {
        "done": "Didn't search Links/Out: it leads outside your Obsidian vault",
        "notes": [],
    }


@pytest.mark.parametrize("path", OUTSIDE)
async def test_refuses_any_place_outside_the_vault(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian, path: str
) -> None:
    error, answer = call(conn, path=path, text="x")
    assert not error and answer["path"] is None
    assert answer["done"] == (
        f"Didn't write {path}: only places inside your Obsidian vault are allowed"
    )
    assert not offline.vault.exists() and not offline.home.exists()
    assert not (offline.vault.parent / "outside.md").exists()


@pytest.mark.parametrize(
    ("tier", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
async def test_writes_makes_and_starts_nothing_unless_the_gate_allows(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian, tier: str, why: str
) -> None:
    put = await api.put(f"/api/v1/autonomy/{CLASS}", json={"tier": tier})
    assert put.status_code == 200, put.text
    assert call(conn, path="Films/Blabla.md", text="x") == (
        False,
        {"done": f"Didn't write Films/Blabla.md: Obsidian write {why} in Autonomy", "path": None},
    )
    assert not offline.vault.exists() and not offline.home.exists()


async def test_a_missing_obsidian_is_said_in_plain_words_not_an_error(
    conn: sqlite3.Connection,
    api: httpx.AsyncClient,
    offline: Obsidian,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("GLUEOS_OBSIDIAN_DIR", str(tmp_path / "no-obsidian-here"))
    assert call(conn, path="Films/Blabla.md", text="x") == (
        False,
        {
            "done": "Didn't write Films/Blabla.md: Obsidian is not installed on this server",
            "path": None,
        },
    )
    assert not offline.vault.exists() and not offline.home.exists()
    health = conn.execute("SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,))
    assert tuple(health.fetchone()) == (None,)  # said on the note, not a failed run


async def test_an_obsidian_that_does_not_start_is_said_in_plain_words(
    conn: sqlite3.Connection,
    api: httpx.AsyncClient,
    session_obsidian: Obsidian,  # only to skip where there is no real command line
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # its own short folder: a real command line beside an app that ends at once
    broken = Path(tempfile.mkdtemp(prefix="glueos-obsidian-test-", dir="/tmp"))
    try:
        (broken / "install").mkdir()
        (broken / "install" / "obsidian-cli").symlink_to(INSTALL / "obsidian-cli")
        (broken / "install" / "obsidian").write_text("#!/bin/sh\nexit 1\n")
        (broken / "install" / "obsidian").chmod(0o755)
        monkeypatch.setenv("GLUEOS_OBSIDIAN_DIR", str(broken / "install"))
        monkeypatch.setenv("GLUEOS_OBSIDIAN_HOME", str(broken / "state"))
        monkeypatch.setenv("GLUEOS_VAULT_DIR", str(broken / "vault"))
        assert call(conn, path="Films/Blabla.md", text="x") == (
            False,
            {"done": "Didn't write Films/Blabla.md: Obsidian did not start", "path": None},
        )
        assert not (broken / "state" / "pid").exists() and running(broken / "state") == []
    finally:
        shutil.rmtree(broken, ignore_errors=True)


def found(conn: sqlite3.Connection, query: str, paths: set[str], **args: Any) -> Any:
    """Search until Obsidian's index holds the notes just written (it indexes as files change)."""
    deadline = time.monotonic() + 10
    while True:
        error, answer = use(conn, SEARCH, query=query, **args)
        assert not error, answer
        if paths <= {n["path"] for n in answer["notes"]} or time.monotonic() > deadline:
            return answer
        time.sleep(0.2)


async def test_search_finds_a_note_by_a_word_of_its_name_or_of_its_text(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    call(conn, path="Find/Moby Whale", text="About a sea creature.")
    call(conn, path="Find/Lisbon", text="# Lisbon\n\nThe pastel de nata at Manteigaria.")

    assert found(conn, "moby", {"Find/Moby Whale.md"}) == {
        "done": 'Found 1 note in your Obsidian vault for "moby"',
        "notes": [{"path": "Find/Moby Whale.md", "excerpt": ""}],  # only its name matched
    }
    assert found(conn, "Manteigaria", {"Find/Lisbon.md"})["notes"] == [
        {"path": "Find/Lisbon.md", "excerpt": "The pastel de nata at Manteigaria."}
    ]
    assert use(conn, SEARCH, query="Manteigaria", folder="Find")[1]["notes"][0]["path"] == (
        "Find/Lisbon.md"
    )
    assert use(conn, SEARCH, query="zebracorn")[1] == {
        "done": 'No note in your Obsidian vault matches "zebracorn"',
        "notes": [],
    }


async def test_search_is_capped_in_notes_and_in_text(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    for name in ("One", "Two", "Three"):
        call(conn, path=f"Cap/{name}", text="capword " + "x" * 300)
    found(conn, "capword", {"Cap/One.md", "Cap/Two.md", "Cap/Three.md"})

    answer = use(conn, SEARCH, query="capword", limit=2)[1]
    assert answer["done"] == 'Found 2 notes in your Obsidian vault for "capword"'
    assert len(answer["notes"]) == 2
    assert all(len(n["excerpt"]) == 200 and n["excerpt"].endswith("…") for n in answer["notes"])
    error, _ = use(conn, SEARCH, query="capword", limit=21)
    assert error  # at most 20, by the tool's schema


async def test_read_returns_the_note_and_says_when_it_was_cut(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    call(conn, path="Long/Short", text="# Short\n\nAll of it.")
    assert use(conn, READ, path="Long/Short")[1] == {
        "done": "Read Long/Short.md from your Obsidian vault",
        "path": "Long/Short.md",
        "text": "# Short\n\nAll of it.",
        "cut": False,
    }
    call(conn, path="Long/Long", text="a" * 20000)
    call(conn, path="Long/Long", text="b" * 100)
    answer = use(conn, READ, path="Long/Long.md")[1]
    assert (answer["text"], answer["cut"]) == ("a" * 20000, True)
    assert answer["done"] == (
        "Read Long/Long.md from your Obsidian vault (only its first 20000 characters: the note"
        " is longer)"
    )
    assert use(conn, READ, path="Long/Nope")[1] == {
        "done": "There is no note Long/Nope.md in your Obsidian vault",
        "path": None,
    }


async def test_a_path_that_differs_only_by_letter_case_is_the_same_note(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    """#474: Obsidian matches letter case exactly, and would write ``films/Blabla 1.md``."""
    call(conn, path="Cased/Blabla", text="# Blabla")
    assert call(conn, path="cased/BLABLA", text="Seen again.")[1] == {
        "done": "Added to Cased/Blabla.md in your Obsidian vault",
        "path": "Cased/Blabla.md",
        "undo": {"tool": BACK, "args": {"path": "Cased/Blabla.md", "added": "Seen again."}},
    }
    assert obsidian.notes("Cased") == {"Blabla.md": "# Blabla\n\nSeen again."}
    assert not (obsidian.vault / "cased").exists()
    assert use(conn, READ, path="CASED/blabla.md")[1]["path"] == "Cased/Blabla.md"


@pytest.mark.parametrize("path", OUTSIDE)
async def test_search_and_read_refuse_any_place_outside_the_vault(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian, path: str
) -> None:
    where = "only places inside your Obsidian vault are allowed"
    assert use(conn, READ, path=path) == (
        False,
        {"done": f"Didn't read {path}: {where}", "path": None},
    )
    assert use(conn, SEARCH, query="x", folder=path) == (
        False,
        {"done": f"Didn't search {path}: {where}", "notes": []},
    )
    assert not offline.vault.exists() and not offline.home.exists()


async def test_search_and_read_change_nothing_so_they_work_with_writing_turned_off(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    call(conn, path="Off/Kept", text="Kept while writing is off.")
    put = await api.put(f"/api/v1/autonomy/{CLASS}", json={"tier": "never"})
    assert put.status_code == 200, put.text
    assert call(conn, path="Off/Kept", text="x")[1]["path"] is None  # writing is off
    assert found(conn, "Kept", {"Off/Kept.md"})["notes"][0]["path"] == "Off/Kept.md"
    assert use(conn, READ, path="Off/Kept")[1]["text"] == "Kept while writing is off."
    tools = {t["name"]: t for t in json.loads((PLUGIN / "plugin.json").read_text())["triggers"]}
    assert (tools["search"]["read_only"], tools["read"]["read_only"]) == (True, True)
    assert "read_only" not in tools["write_note"]


class Model:
    """The assistant, scripted: ``script`` gets a tool caller and returns the answer text. The
    tools are the real ones, called through the run's own scope, as pi would call them."""

    name = "fake"

    def __init__(self, db_path: Path, script: Callable[[Callable[..., Any]], str]) -> None:
        self.db_path, self.script = db_path, script
        self.scopes: list[Scope] = []
        self.calls: list[dict[str, Any]] = []

    def port(self, scope: Scope) -> "Model":
        self.scopes.append(scope)
        return self

    async def run_task(self, **kwargs: Any) -> HarnessResult:
        self.calls.append(kwargs)
        conn = db.connect(self.db_path)
        try:

            def tool(name: str, **args: Any) -> Any:
                assert name in kwargs["allowed_tools"]
                result = call_tool(conn, self.scopes[-1], name, args)
                report_tool(name, result=result)
                return result

            answer = self.script(tool)
        finally:
            conn.close()
        output = {"answer": answer}
        return HarnessResult(ok=True, text=json.dumps(output), output=output)


async def test_a_capture_about_a_title_with_a_note_adds_to_that_note(
    conn: sqlite3.Connection,
    api: httpx.AsyncClient,
    obsidian: Obsidian,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capture run looks for the title's note first and adds to it: no second note."""
    call(conn, path="Seen/Arrival", text="# Arrival\n\nWatched it in 2016. 9/10.")
    found(conn, "Arrival", {"Seen/Arrival.md"})

    def script(tool: Callable[..., Any]) -> str:
        (hit,) = tool(SEARCH, query="Arrival")["notes"]
        tool(TOOL, path=hit["path"], text="Watched it again. Still a 9.")
        return "Added to the note about Arrival."

    model = Model(db_path, script)
    monkeypatch.setattr(capture, "harness_port", model.port)
    note = (await api.post("/api/v1/ingest", json={"text": "Watched Arrival again, a 9"})).json()

    assert obsidian.notes("Seen") == {
        "Arrival.md": "# Arrival\n\nWatched it in 2016. 9/10.\n\nWatched it again. Still a 9."
    }
    lines = conn.execute(
        "SELECT a2ui_data ->> '$.lines' FROM surfaces WHERE target_object_id = ?",
        (note["object"]["id"],),
    ).fetchone()[0]
    assert "add to that note rather than writing a second" in model.calls[0]["prompt"]
    # the search is no action on the note: one line, for what was written
    assert [line["text"] for line in json.loads(lines)] == [
        "Added to Seen/Arrival.md in your Obsidian vault"
    ]


async def test_a_question_about_something_only_in_the_vault_is_answered_from_its_note(
    conn: sqlite3.Connection,
    api: httpx.AsyncClient,
    obsidian: Obsidian,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call(conn, path="Trips/Porto", text="Best francesinha: Café Santiago, on the second night.")
    found(conn, "francesinha", {"Trips/Porto.md"})

    def script(tool: Callable[..., Any]) -> str:
        (hit,) = tool(SEARCH, query="francesinha")["notes"]
        text = tool(READ, path=hit["path"])["text"]
        return f"{text.split(':')[1].split(',')[0].strip()}, says your note {hit['path']}."

    model = Model(db_path, script)
    monkeypatch.setattr(cmd, "harness_port", model.port)
    asked = await api.post("/api/v1/cmd", json={"prompt": "Where was the best francesinha?"})
    assert asked.status_code == 202, asked.text

    talk = (await api.get(f"/api/v1/objects/{asked.json()['object_id']}")).json()
    assert [b["text"] for b in talk["blocks"]["blocks"]][-1] == (
        "Café Santiago, says your note Trips/Porto.md."
    )
    (run,) = model.calls
    assert {SEARCH, READ} <= set(run["allowed_tools"])
    assert "name the note or place your answer comes from" in run["prompt"]


# --- PLG.64: write_note says how it is taken back, and take_back_note does it ---


def take_back(conn: sqlite3.Connection, **args: Any) -> Any:
    """Core's Undo on the note's line: the plugin's own way back, as ``runtime`` calls it. It
    writes the vault's file itself, so these need no Obsidian running."""
    return runtime.undo_tool(
        conn, ID, BACK, args, plugins_dir=registry.plugin_dirs(), policy=load_policy()
    )[0]


async def test_take_back_is_not_in_the_assistants_tool_list(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian
) -> None:
    names = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    assert TOOL in names and f"obsidian__{BACK}" not in names
    tools = {t["name"]: t for t in json.loads((PLUGIN / "plugin.json").read_text())["triggers"]}
    assert tools[BACK]["undo_only"] is True
    assert "undo_only" not in tools["write_note"]


async def test_take_back_removes_the_note_it_wrote(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian
) -> None:
    note = offline.vault / "Films" / "Blabla.md"
    note.parent.mkdir(parents=True)
    note.write_text("# Blabla\n\nA 5 for me.")

    assert take_back(conn, path="Films/Blabla.md") == {
        "done": "Took Films/Blabla.md out of your Obsidian vault"
    }
    assert not note.exists() and note.parent.is_dir()


async def test_take_back_removes_only_the_part_it_added(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian
) -> None:
    note = offline.vault / "Films" / "Blabla.md"
    note.parent.mkdir(parents=True)
    note.write_text("# Blabla\n\nA 5 for me.\n\nSeen again, still a 5.")

    assert take_back(conn, path="Films/Blabla.md", added="Seen again, still a 5.") == {
        "done": "Took what was added back out of Films/Blabla.md in your Obsidian vault"
    }
    assert note.read_text() == "# Blabla\n\nA 5 for me."


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"path": "Films/Gone.md"}, "there is no note Films/Gone.md in your Obsidian vault"),
        ({"path": "Films/Blabla.md", "added": "something else"},
         "Films/Blabla.md has changed since"),
        ({"path": "../outside.md"}, "only places inside your Obsidian vault are allowed"),
    ],
)  # fmt: skip
async def test_take_back_that_cannot_be_done_raises_in_the_owners_words(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian,
    given: dict[str, str], why: str,
) -> None:  # fmt: skip
    note = offline.vault / "Films" / "Blabla.md"
    note.parent.mkdir(parents=True)
    note.write_text("# Blabla\n\nA 5 for me.")

    with pytest.raises(Exception) as raised:
        take_back(conn, **given)
    assert str(raised.value) == why
    assert getattr(type(raised.value), "for_owner", False) is True  # the owner reads it
    assert note.read_text() == "# Blabla\n\nA 5 for me."


@pytest.mark.parametrize(
    ("tier", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
async def test_take_back_changes_nothing_unless_the_gate_allows(
    conn: sqlite3.Connection, api: httpx.AsyncClient, offline: Obsidian, tier: str, why: str
) -> None:
    note = offline.vault / "Films" / "Blabla.md"
    note.parent.mkdir(parents=True)
    note.write_text("# Blabla")
    assert (await api.put(f"/api/v1/autonomy/{CLASS}", json={"tier": tier})).status_code == 200

    with pytest.raises(Exception) as raised:
        take_back(conn, path="Films/Blabla.md")
    assert str(raised.value) == f"Obsidian write {why} in Autonomy"
    assert note.exists()


async def test_write_note_says_how_it_is_taken_back_and_the_round_trip_works(
    conn: sqlite3.Connection, api: httpx.AsyncClient, obsidian: Obsidian
) -> None:
    wrote = call(conn, path="Undone/Blabla", text="A 5 for me.")[1]
    assert wrote["undo"] == {"tool": BACK, "args": {"path": "Undone/Blabla.md"}}

    added = call(conn, path="Undone/Blabla", text="Seen again.")[1]
    assert added["undo"] == {
        "tool": BACK, "args": {"path": "Undone/Blabla.md", "added": "Seen again."},
    }  # fmt: skip
    assert obsidian.notes("Undone") == {"Blabla.md": "A 5 for me.\n\nSeen again."}

    take_back(conn, **added["undo"]["args"])
    assert obsidian.notes("Undone") == {"Blabla.md": "A 5 for me."}
    take_back(conn, **wrote["undo"]["args"])
    assert obsidian.notes("Undone") == {}
