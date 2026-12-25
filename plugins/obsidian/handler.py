"""Three assistant tools on the Obsidian vault this connector keeps: ``write_note`` writes a note
or adds to its end, ``search`` finds notes by the words of their name and text, ``read`` returns a
note's text; and ``take_back_note``, the way back from ``write_note``, which core alone calls
(``undo_only``) for Undo on the note's line (PLG.64). No model calls.

Every note is written, found and read by Obsidian itself through its own command line
(``obsidian-cli``, the binary Obsidian registers as ``obsidian``): ``append`` when the note exists,
``create`` when it does not, ``search:context`` and ``read``. That command only talks to a running
Obsidian, so the connector starts one where the handler runs, without a screen
(``--ozone-platform=headless``), the first time it is needed, and leaves it running for the next
call. A lock file keeps two calls from starting two.

That Obsidian is the connector's own. Its configuration and its command-line socket live in
``GLUEOS_OBSIDIAN_HOME`` (default ``~/.local/state/glueos-obsidian``), never in
``~/.config/obsidian``, so it does not meet an Obsidian the owner runs on the same machine, and two
containers that share the vault each keep their own. It gets only ``PATH``, ``HOME`` and
``XDG_RUNTIME_DIR``: none of the server's keys.

The vault is the folder of the plugin's ``vault_dir`` setting (``ctx.config``, which reaches the
handler wherever it runs), else ``GLUEOS_VAULT_DIR`` for an install that set it, else ``vault/``
next to the database. Obsidian has
no command that makes a vault: a vault is a folder its configuration names. So a start makes the
folder and writes ``obsidian.json`` with that vault, the command line turned on and updates off (the
installed Obsidian is the one that runs). Obsidian is looked for in ``GLUEOS_OBSIDIAN_DIR`` (default
``/opt/obsidian``, the folder that holds ``obsidian`` and ``obsidian-cli``).

``write_note`` says how it is taken back: its answer's ``undo`` names ``take_back_note`` with the
path Obsidian reported and, when it added to a note that was already there, exactly the text it
added. Taking it back removes the note it created, or that text from the note's end, writing the
vault's file itself: Obsidian's command line can neither remove a note nor rewrite one, and the
running Obsidian reads the change as it reads any made beside it. A gate that no longer allows a
write, a note that is gone and one that no longer ends with what was added each raise, so the
owner's line says it was not taken back and keeps its Undo.

A path the model picks must stay inside the vault: relative, no ``..``, no hidden part
(``.obsidian``), ``.md`` added if missing, and once symlinks are resolved still under the vault.
A note whose path differs only by letter case is the same note (``films/blabla`` reads and adds to
``Films/Blabla.md``), found in Obsidian's own list of notes. Nothing is written unless ``ctx.gate``
allows ``obsidian_write``; ``search`` and ``read`` change nothing and ask no gate. They are capped:
at most ``FOUND_MAX`` notes with an excerpt of ``EXCERPT_MAX`` characters each, and the first
``READ_MAX`` characters of a note, saying when it was cut. Every answer carries ``done``, one
sentence in plain words; when Obsidian is missing, does not start or does not answer, ``done`` says
so and nothing raises.

What the command line does that this file works around (seen in Obsidian 1.12.7 and 1.15.1):

- once it reaches the app it exits 0 whatever happened: an error is its text (``Error: ...``,
  ``Vault not found.``), and no text at all means the app ended before it answered; exit 1 means
  no app was there;
- ``create`` on a note that exists writes ``Name 1.md`` beside it, so ``append`` is tried first and
  the path Obsidian reports is the one ``done`` names; ``append`` and ``read`` match a path's
  letter case exactly, so a path they do not find is looked up in ``files``;
- a note with no text, and ``files`` with none to list, answer nothing, as an app that ended does:
  the app is asked whether it knows the vault to tell the two apart;
- ``search:context`` lists a note found only by its name with no matching lines, and a line once
  for each word it matched;
- ``append`` puts one line break before the text, so the text is sent with one more: a blank line
  parts it from what was there, and a note ends without a line break, as Obsidian writes them;
- in ``content`` a backslash followed by ``n`` or ``t`` becomes a line break or a tab and cannot be
  escaped, so a text that holds one (``\\theta``, ``C:\\new``) is sent in pieces cut between the
  backslash and the letter, the later pieces with ``append inline``.
"""

import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import NamedTuple

CLASS = "obsidian_write"
TAKE_BACK = "take_back_note"  # the way back from write_note, which core calls for Undo (PLG.64)
CLI_SECONDS = 15  # one command; a healthy Obsidian answers in milliseconds
START_SECONDS = 30
STOP_SECONDS = 5
WRITE_SECONDS = 60  # one note, however many pieces
FOUND_MAX = 20  # notes one search returns
FOUND_DEFAULT = 10
EXCERPT_MAX = 200  # characters of matching text shown for each note found
READ_MAX = 20_000  # characters of a note read returns
NOT_FOUND = re.compile(r'Error: File "(.*)" not found\.')
NO_MATCH = "No matches found."
FLAGS = ("--no-sandbox", "--disable-gpu", "--ozone-platform=headless", "--disable-dev-shm-usage")
# A helper that exits at once starts the app, so the app is no child of this process: it outlives
# the run that started it, and init reaps it when it ends. Its output is dropped: Obsidian prints
# every command it receives, note text included.
LAUNCH = (
    "import subprocess, sys; n = subprocess.DEVNULL; "
    "print(subprocess.Popen(sys.argv[1:], stdin=n, stdout=n, stderr=n, start_new_session=True).pid)"
)
STALE = ("Vault not found.", "Command line interface is not enabled.")


class Problem(Exception):
    """The note could not be written; the message is the reason in plain words."""

    for_owner = True  # they are the owner's words: the plugin page and a failed Undo show them


class Setup(NamedTuple):
    app: Path
    cli: Path
    vault: Path
    vault_id: str  # the key of the vault in obsidian.json, and what ``vault=`` targets
    home: Path  # this connector's own Obsidian: config/, run/, lock, pid

    @property
    def env(self):
        path = os.environ.get("PATH") or os.defpath
        return {"PATH": path, "HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.home / "run")}


def handle(ctx, trigger, payload):
    if trigger["name"] == "search":
        return _search(ctx, payload)
    if trigger["name"] == "read":
        return _read(ctx, payload)
    if trigger["name"] == TAKE_BACK:
        return _take_back(ctx, payload)
    return _write_note(ctx, payload)


def _search(ctx, payload):
    query = " ".join(payload["query"].split())
    limit = min(int(payload.get("limit") or FOUND_DEFAULT), FOUND_MAX)
    if not query:
        return {"done": "Didn't search: there were no words to look for", "notes": []}
    command = ["search:context", f"query={query}", f"limit={limit}", "format=json"]
    setup = _setup(ctx)
    if folder := payload.get("folder"):
        rel, problem = _relative(folder, note=False)
        if not problem and not (setup.vault / rel).resolve().is_relative_to(setup.vault):
            problem = "it leads outside your Obsidian vault"
        if problem:
            return {"done": f"Didn't search {folder}: {problem}", "notes": []}
        command.append(f"path={rel}")
    try:
        said = _ask(setup, *command)
    except Problem as exc:
        return {"done": f"Couldn't search your Obsidian vault: {exc}", "notes": []}
    try:
        found = [] if said == NO_MATCH else json.loads(said)
    except ValueError:
        return {"done": f"Couldn't search your Obsidian vault: {_said(said)}", "notes": []}
    notes = []
    for hit in found[:limit] if isinstance(found, list) else []:
        lines = [m.get("text") for m in hit.get("matches") or [] if isinstance(m, dict)]
        lines = list(dict.fromkeys(" ".join(t.split()) for t in lines if isinstance(t, str)))
        notes.append({"path": str(hit.get("file")), "excerpt": _cut(" … ".join(lines))})
    if not notes:
        return {"done": f'No note in your Obsidian vault matches "{query}"', "notes": []}
    some = "1 note" if len(notes) == 1 else f"{len(notes)} notes"
    return {"done": f'Found {some} in your Obsidian vault for "{query}"', "notes": notes}


def _read(ctx, payload):
    rel, problem = _relative(payload["path"])
    if problem:
        return {"done": f"Didn't read {payload['path']}: {problem}", "path": None}
    setup = _setup(ctx)
    if not (setup.vault / rel).resolve().is_relative_to(setup.vault):
        return {"done": f"Didn't read {rel}: it leads outside your Obsidian vault", "path": None}
    try:
        said = _ask(setup, "read", f"path={rel}", empty_ok=True)
        if NOT_FOUND.fullmatch(said) and (same := _same_note(setup, str(rel))):
            rel, said = same, _ask(setup, "read", f"path={same}", empty_ok=True)
    except Problem as exc:
        return {"done": f"Couldn't read {rel}: {exc}", "path": None}
    if NOT_FOUND.fullmatch(said):
        return {"done": f"There is no note {rel} in your Obsidian vault", "path": None}
    cut = len(said) > READ_MAX
    done = f"Read {rel} from your Obsidian vault"
    if cut:
        done += f" (only its first {READ_MAX} characters: the note is longer)"
    return {"done": done, "path": str(rel), "text": said[:READ_MAX], "cut": cut}


def _cut(text):
    return text if len(text) <= EXCERPT_MAX else text[: EXCERPT_MAX - 1] + "…"


def _same_note(setup, path):
    """The note whose path is ``path`` but for letter case, from Obsidian's list, or None."""
    wanted = path.casefold()
    listed = _ask(setup, "files", "ext=md", empty_ok=True).splitlines()
    return next((p for p in listed if p.casefold() == wanted), None)


def _write_note(ctx, payload):
    rel, problem = _relative(payload["path"])
    if problem:
        return {"done": f"Didn't write {payload['path']}: {problem}", "path": None}
    setup = _setup(ctx)
    if not (setup.vault / rel).resolve().is_relative_to(setup.vault):
        return {"done": f"Didn't write {rel}: it leads outside your Obsidian vault", "path": None}
    verdict = ctx.gate(CLASS).verdict
    if verdict != "allow":
        why = "is turned off" if verdict == "deny" else "asks first"
        return {"done": f"Didn't write {rel}: Obsidian write {why} in Autonomy", "path": None}
    added = payload["text"].strip("\n")
    try:
        verb, path = _write(setup, str(rel), added)
    except Problem as exc:
        return {"done": f"Didn't write {rel}: {exc}", "path": None}
    args = {"path": path} if verb == "Wrote" else {"path": path, "added": added}
    return {"done": f"{verb} {path} in your Obsidian vault", "path": path,
            "undo": {"tool": TAKE_BACK, "args": args}}  # fmt: skip


def _take_back(ctx, payload):
    """Take ``write_note`` back on the note it names: the note it wrote goes out of the vault, and
    the part it added to a note that was already there is removed from its end. The file is
    changed in the vault itself, Obsidian's command line having no way to remove a note or to
    rewrite one; the running Obsidian reads the change as it reads any other made beside it.
    Raises when Autonomy does not allow a write, when the note is gone, or when it no longer ends
    with what was added, so the owner's line says it was not taken back and keeps its Undo."""
    rel, problem = _relative(payload["path"])
    if problem:
        raise Problem(problem)
    setup = _setup(ctx)
    note = (setup.vault / rel).resolve()
    if not note.is_relative_to(setup.vault):
        raise Problem("it leads outside your Obsidian vault")
    verdict = ctx.gate(CLASS).verdict
    if verdict != "allow":
        why = "is turned off" if verdict == "deny" else "asks first"
        raise Problem(f"Obsidian write {why} in Autonomy")
    added = payload.get("added")
    try:
        if added is None:
            note.unlink()
            return {"done": f"Took {rel} out of your Obsidian vault"}
        held = note.read_text(encoding="utf-8")
        if not held.endswith(added):
            raise Problem(f"{rel} has changed since")
        note.write_text(held[: len(held) - len(added)].rstrip("\n"), encoding="utf-8")
    except FileNotFoundError:
        raise Problem(f"there is no note {rel} in your Obsidian vault") from None
    except OSError:
        raise Problem(f"{rel} could not be changed in your Obsidian vault") from None
    return {"done": f"Took what was added back out of {rel} in your Obsidian vault"}


def stop():
    """Stop the Obsidian this connector started, if it runs; the next call starts it again."""
    setup = _setup()
    if setup.home.is_dir():
        with _locked(setup):
            _stop(setup)


def _setup(ctx=None):
    """Where Obsidian is and which vault it opens. The vault is the plugin's setting; what the
    environment says is only the fallback for an install that set it there first."""
    env = os.environ
    folder = Path(env.get("GLUEOS_OBSIDIAN_DIR") or "/opt/obsidian")
    database = Path(env.get("GLUEOS_DB") or "data/glueos.db")
    chosen = str(ctx.config.get("vault_dir") or "").strip() if ctx is not None else ""
    vault = Path(chosen or env.get("GLUEOS_VAULT_DIR") or database.parent / "vault").resolve()
    home = Path(env.get("GLUEOS_OBSIDIAN_HOME") or Path.home() / ".local/state/glueos-obsidian")
    vault_id = hashlib.sha256(str(vault).encode()).hexdigest()[:16]
    return Setup(folder / "obsidian", folder / "obsidian-cli", vault, vault_id, home.resolve())


def _relative(path, note=True):
    """The path inside the vault (a note's, ``.md`` added, unless ``note`` is false), or the
    reason it is refused, in plain words."""
    rel = PurePosixPath(path.replace("\\", "/"))
    if not rel.parts or rel.is_absolute() or ":" in rel.parts[0]:
        return None, "only places inside your Obsidian vault are allowed"
    if any(part in ("", "..") or part.startswith(".") for part in rel.parts):
        return None, "only places inside your Obsidian vault are allowed"
    if note and rel.suffix.lower() != ".md":
        rel = rel.with_name(rel.name + ".md")
    return rel, None


def _write(setup, path, text):
    """Add ``text`` to the note, or write the note: ``(verb, path)`` as Obsidian reports them."""
    if not text.strip():
        raise Problem("there was no text to write")
    deadline = time.monotonic() + WRITE_SECONDS
    first, *rest = re.split(r"(?<=\\)(?=[nt])", text)
    said = _ask(setup, "append", f"path={path}", "content=\n" + first)
    if said.startswith("Appended to: "):
        verb, path = "Added to", said.removeprefix("Appended to: ")
    elif NOT_FOUND.fullmatch(said) and (same := _same_note(setup, path)):
        said = _ask(setup, "append", f"path={same}", "content=\n" + first)
        if not said.startswith("Appended to: "):
            raise Problem(_said(said))
        verb, path = "Added to", said.removeprefix("Appended to: ")
    elif NOT_FOUND.fullmatch(said):
        said = _ask(setup, "create", f"path={path}", "content=" + first)
        if not said.startswith("Created: "):
            raise Problem(_said(said))
        verb, path = "Wrote", said.removeprefix("Created: ")
    else:
        raise Problem(_said(said))
    for piece in rest:
        said = _ask(setup, "append", f"path={path}", "content=" + piece, "inline")
        if not said.startswith("Appended to: ") or time.monotonic() > deadline:
            raise Problem("Obsidian stopped before the end of the text")
    return verb, path


def _said(answer):
    words = answer.strip().splitlines()[0].removeprefix("Error: ")[:200] if answer.strip() else ""
    return f'Obsidian said "{words}"' if words else "Obsidian gave no answer"


def _ask(setup, *command, empty_ok=False):
    """Run one command on the vault and return Obsidian's answer, starting Obsidian (or starting
    it again when the one that runs does not know this vault, or ended before it answered) at
    most once. With ``empty_ok`` no answer is an answer when the app still knows the vault."""
    for started in (False, True):
        reached, said = _cli(setup, f"vault={setup.vault_id}", *command)
        if reached and said and not said.startswith(STALE):
            return said
        if reached and not said and empty_ok and _knows_vault(setup):
            return said
        if not started:
            _start(setup)
    raise Problem("Obsidian did not open the vault")


def _cli(setup, *args):
    """``(an app answered, what it said)`` for one run of Obsidian's command line."""
    return _run(setup, [str(setup.cli), *args], "/")


def _run(setup, argv, cwd):
    try:
        ran = subprocess.run(
            argv, env=setup.env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=CLI_SECONDS, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        raise Problem("Obsidian did not answer in time") from None
    except ValueError:  # a NUL, or a character that is no text
        raise Problem("it holds characters a note cannot hold") from None
    except OSError:
        raise Problem("Obsidian is not installed on this server") from None
    return ran.returncode == 0, ran.stdout.strip("\n")


def _start(setup):
    """Make sure this connector's Obsidian runs with the vault open. One caller at a time: the
    others wait on the lock and find it running."""
    if not (os.access(setup.app, os.X_OK) and os.access(setup.cli, os.X_OK)):
        raise Problem("Obsidian is not installed on this server")
    try:
        setup.vault.mkdir(parents=True, exist_ok=True)
        (setup.home / "run").mkdir(parents=True, exist_ok=True)
        setup.home.chmod(0o700)
        with _locked(setup):
            if _knows_vault(setup):
                return  # another call started it while this one waited
            _stop(setup)
            config = setup.home / "config"
            config.mkdir(exist_ok=True)
            # what a killed Obsidian leaves behind, which can keep the next one from starting
            for left in (*config.glob("Singleton*"), setup.home / "run" / ".obsidian-cli.sock"):
                left.unlink(missing_ok=True)
            vaults = {setup.vault_id: {"path": str(setup.vault), "ts": _now_ms(), "open": True}}
            settings = {"vaults": vaults, "cli": True, "updateDisabled": True}
            (config / "obsidian.json").write_text(json.dumps(settings), encoding="utf-8")
            argv = [str(setup.app), *FLAGS, f"--user-data-dir={config}"]
            ok, out = _run(setup, [sys.executable, "-I", "-c", LAUNCH, *argv], setup.home)
            if not (ok and out.isdigit()):
                raise Problem("Obsidian did not start")
            pid = int(out)
            (setup.home / "pid").write_text(out, encoding="utf-8")
            deadline = time.monotonic() + START_SECONDS
            while not _knows_vault(setup):
                if _gone(pid) or time.monotonic() > deadline:
                    _stop(setup)
                    raise Problem("Obsidian did not start")
                time.sleep(0.2)
    except OSError:
        raise Problem("Obsidian could not be set up on this server") from None


def _knows_vault(setup):
    reached, said = _cli(setup, f"vault={setup.vault_id}", "vault", "info=path")
    return reached and said == str(setup.vault)


def _stop(setup):
    """Stop the Obsidian this connector started (the caller holds the lock): ask, wait, then
    kill its whole process group."""
    pid_file = setup.home / "pid"
    try:
        pid = int(pid_file.read_text(encoding="utf-8"))
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        pid, args = 0, []
    # the pid file may be older than a restart of the machine: only ever signal our own app
    if f"--user-data-dir={setup.home / 'config'}".encode() in args:
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + STOP_SECONDS
            while not _gone(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            if not _gone(pid):
                os.killpg(pid, signal.SIGKILL)  # it was started as the leader of its own group
        except ProcessLookupError:
            pass
    pid_file.unlink(missing_ok=True)


def _gone(pid):
    """No such process, or one that has ended and only waits to be reaped."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True
    return stat.rpartition(")")[2].split()[:1] == ["Z"]


@contextmanager
def _locked(setup):
    with (setup.home / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _now_ms():
    return int(time.time() * 1000)
