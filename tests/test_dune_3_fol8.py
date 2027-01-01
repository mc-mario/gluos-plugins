"""FOL.8: the "Dune 3" case of #1091, from a wish typed in one line to what the owner thought of it.

Real app, database, queue (immediate), Floppy connector and a notes folder connector (the core's
``fixtures/plugins/notes-folder``), driven over HTTP on a clock the test moves. Faked: Floppy's
HTTP edge (``test_floppy_plugin``), which here remembers what it is told, and the model, scripted
to do what its prompt says. Each ``step_<n>_...``
is the step of #1091 it is named after. Posting the review to Letterboxd (the end of step 4) is not
built: FOL.7.
"""

import io
import json
import re
import shutil
import sys
import urllib.request
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos import tasks
from glueos.domain import capture, glance
from glueos.harness import HarnessResult
from glueos.mcp_tools import Scope
from tests.shipped import FIXTURES
from tests.test_capture_run import FakeHarness, answer, ingest
from tests.test_floppy_plugin import (
    BASE,
    DUNES,
    PLUGINS,
    TOKEN,
    Floppy,
    consumption,
    envelope,
    result,
)
from tests.test_floppy_plugin import floppy as offline_floppy  # noqa: F401
from tests.test_floppy_plugin import state as history
from tests.test_learned_fol1 import save, text_of

WANT = "Quiero ir a ver la película de Dune 3"
WISH = "- A film I want to watch goes on my Floppy list; ask me a week later whether I saw it."
SEEN, THOUGHT = "¿Has visto ya Dune 3?", "¿Qué te pareció Dune 3?"
YES, NOT_YET = "Sí, la vi ayer", "Todavía no"
REVIEW = "Un 9. El final me dejó clavado en la butaca."
PLAN, RECORD, WRITE = "floppy__plan", "floppy__record", "notes_folder__write_note"
CARD = "[Dune 3]"
MADRID = ZoneInfo("Europe/Madrid")
Client = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


class _AnyDatetime(type):
    def __instancecheck__(cls, value: object) -> bool:
        return isinstance(value, datetime)


class Clock(datetime, metaclass=_AnyDatetime):
    """The wall clock, moved ``ahead``."""

    ahead: ClassVar[timedelta] = timedelta()

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Any:
        return datetime.now(tz) + cls.ahead

    @classmethod
    def move_to(cls, at: datetime) -> None:
        """To ``at``, and run what the queue's timer runs every few minutes."""
        cls.ahead = at - datetime.now(UTC)
        tasks.expire_stale_nodes()
        tasks.recompose_glance()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> type[Clock]:
    monkeypatch.setattr(Clock, "ahead", timedelta())
    for name, module in list(sys.modules.items()):
        if name.split(".")[0] == "glueos" and getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", Clock)
    return Clock


@pytest.fixture
def floppy(offline_floppy: Floppy, monkeypatch: pytest.MonkeyPatch) -> Floppy:  # noqa: F811
    """Holds one film, and keeps the entry it is told to add or change."""
    offline_floppy.search = envelope(result("Dune 3", "1170608", 2026))

    def urlopen(request: urllib.request.Request, timeout: float | None = None) -> io.BytesIO:
        said = offline_floppy.urlopen(request, timeout)
        if request.get_method() in ("POST", "PATCH"):
            sent = json.loads(said.getvalue())
            entry = consumption(sent["status"], sent.get("end_date"), score=sent.get("score"))
            offline_floppy.state = history(entry)
        return said

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return offline_floppy


class Assistant(FakeHarness):
    """The model: it knows only its prompt, so the wish, the date and the answers come from it.
    ``knows`` is the catalog's name for the film, which it gives only once Floppy lists it."""

    knows = ""

    async def run_task(self, **kwargs: Any) -> HarnessResult:
        prompt = kwargs["prompt"]
        told = re.findall(r"^- (.+) \(answered: (.+)\)$", prompt, re.MULTILINE)
        today = re.search(r"It is now \w+ (\S+) \S+ in Europe/Madrid", prompt)
        assert today is not None and WISH in prompt
        film = {"kind": "film", "title": "Dune 3"}
        if not told:
            named = [(PLAN, {**film, "catalog_title": self.knows})] if self.knows else []
            self.plan = [(PLAN, film), *named, self.ask(SEEN, self.morning(today[1], 7))]
        elif told[-1] == (SEEN, NOT_YET):
            self.plan = [self.ask(SEEN, self.morning(today[1], 10))]
        elif told[-1] == (SEEN, YES):
            now = re.search(r"at once while they are here \(shows_at (\S+), which is now\)", prompt)
            assert now is not None
            self.plan = [self.ask(THOUGHT, now[1])]
        else:
            note = {"path": "Films/Dune 3.md", "text": f"# Dune 3\n\n{told[-1][1]}"}
            assert f"{self.knows} (2026)" in prompt or not self.knows
            called = {"catalog_title": self.knows} if self.knows else {}
            self.plan = [(RECORD, {**film, **called, "rating": 9}), (WRITE, note)]
        return await super().run_task(**kwargs)

    @staticmethod
    def ask(question: str, shows_at: str) -> tuple[str, dict[str, Any]]:
        form = {"question": question, "input": {"type": "text"}, "shows_at": shows_at}
        return "ask_human", form

    @staticmethod
    def morning(today: str, days: int) -> str:
        day = datetime.fromisoformat(f"{today}T10:00").replace(tzinfo=MADRID)
        return (day + timedelta(days=days)).isoformat()


@pytest.fixture
def assistant(monkeypatch: pytest.MonkeyPatch, db_path: Path) -> Assistant:
    fake = Assistant(db_path)

    def port(scope: Scope) -> Assistant:
        fake.scopes.append(scope)
        return fake

    monkeypatch.setattr(capture, "harness_port", port)
    return fake


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    (tmp_path / "vault").mkdir()
    return tmp_path / "vault"


@pytest.fixture
async def home(
    make_client: Client, tmp_path: Path, vault: Path, clock: type[Clock], floppy: Floppy,
    assistant: Assistant,
) -> AsyncIterator[httpx.AsyncClient]:  # fmt: skip
    """The owner's install: both connectors on, and the line about films to watch in their text."""
    folder = tmp_path / "plugins"
    shutil.copytree(PLUGINS / "floppy", folder / "floppy")
    shutil.copytree(FIXTURES / "notes-folder", folder / "notes-folder")
    configs = {
        "floppy": {"base_url": BASE, "token": TOKEN},
        "notes-folder": {"folder": str(vault)},
    }
    env = {"GLUEOS_PLUGINS_DIR": str(folder), "GLUEOS_TIMEZONE": "Europe/Madrid"}
    async with make_client(**env) as client:
        for plugin, config in configs.items():
            on = await client.post(f"/api/v1/plugins/{plugin}/enable", json={"config": config})
            assert on.status_code in (200, 204)  # 200 with Floppy's check (PST.13)
        assert (await save(client, await text_of(client), WISH)).status_code == 200
        yield client


async def now_shows(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    """The questions in Now, each with the context its buttons send."""
    listed = (await client.get("/api/v1/surfaces", params={"slot": "glance"})).json()
    (now,) = [s for s in listed if s["surface_id"] == glance.GLANCE_ID]
    parts = {c["id"]: c for c in now["a2ui_components"]}
    return {
        c["text"]: parts[i.removesuffix("_q") + "_no"]["action"]["event"]["context"]
        for i, c in parts.items()
        if i.endswith("_q")
    }


async def note_says(client: httpx.AsyncClient, note_id: str) -> list[str]:
    params = {"slot": "object.footer", "target_object_id": note_id}
    (lines,) = (await client.get("/api/v1/surfaces", params=params)).json()
    return [line["text"] for line in lines["a2ui_data"]["lines"] if line["ok"]]


async def note_holds(client: httpx.AsyncClient, note_id: str) -> list[str]:
    """The owner's words after the title, and the card Floppy left by the film's name (FST.11)."""
    note = (await client.get(f"/api/v1/objects/{note_id}")).json()
    return [block.get("text") or f"[{block['label']}]" for block in note["blocks"]["blocks"]]


def in_floppy(floppy: Floppy) -> list[tuple[int, float | None]]:
    return [(c["status"], c["score"]) for c in floppy.state["consumptions"]]


def ten_in(days: int) -> datetime:
    day = Clock.now(MADRID) + timedelta(days=days)
    return day.replace(hour=10, minute=0, second=0, microsecond=0)


def asks_again(day: datetime) -> str:
    return f"Asks again on {day:%A} {day.day} {day:%B}"


async def step_1_the_owner_writes_what_they_want_to_see(client: httpx.AsyncClient) -> str:
    return str((await ingest(client, WANT))["id"])


async def step_2_it_is_put_in_floppy_as_want_to_watch(
    client: httpx.AsyncClient, floppy: Floppy, note_id: str, week: datetime
) -> None:
    assert in_floppy(floppy) == [(0, None)]
    assert await note_says(client, note_id) == [
        "Added Dune 3 (2026) to your Floppy list of what to watch",
        asks_again(week),
    ]


async def step_3_a_week_later_now_asks_whether_they_have_seen_it(
    client: httpx.AsyncClient, week: datetime
) -> None:
    assert await now_shows(client) == {}
    Clock.move_to(week - timedelta(minutes=10))
    assert await now_shows(client) == {}
    Clock.move_to(week + timedelta(minutes=5))
    assert list(await now_shows(client)) == [SEEN]


async def says(client: httpx.AsyncClient, question: str, value: str) -> None:
    context = (await now_shows(client))[question]
    assert (await answer(client, "answer", **context, value=value)).status_code == 200


async def step_4_if_they_have_it_asks_what_they_thought_at_once(
    client: httpx.AsyncClient, floppy: Floppy
) -> None:
    await says(client, SEEN, YES)
    assert list(await now_shows(client)) == [THOUGHT]
    assert in_floppy(floppy) == [(0, None)]


async def step_4_marks_it_as_watched_with_the_rating_and_keeps_the_review(
    client: httpx.AsyncClient, floppy: Floppy, vault: Path, note_id: str
) -> None:
    await says(client, THOUGHT, REVIEW)
    assert in_floppy(floppy) == [(3, 9)]
    assert len(floppy.posted("POST")) == len(floppy.posted("PATCH")) == 1  # the same entry
    assert await note_holds(client, note_id) == [CARD, YES, REVIEW]
    assert (vault / "Films" / "Dune 3.md").read_text() == f"# Dune 3\n\n{REVIEW}\n"
    assert await note_says(client, note_id) == [
        "Marked Dune 3 (2026) as watched in Floppy",
        "Wrote Films/Dune 3.md in your notes folder",
    ]
    assert await now_shows(client) == {}


async def step_4_if_not_yet_it_asks_again_later(
    client: httpx.AsyncClient, floppy: Floppy, note_id: str
) -> None:
    later = ten_in(10)
    await says(client, SEEN, NOT_YET)
    assert await now_shows(client) == {}
    assert asks_again(later) in await note_says(client, note_id)
    Clock.move_to(later - timedelta(minutes=10))
    assert await now_shows(client) == {}
    Clock.move_to(later + timedelta(minutes=5))
    assert list(await now_shows(client)) == [SEEN]
    assert in_floppy(floppy) == [(0, None)]


async def step_4_dismiss_drops_it_for_good(
    client: httpx.AsyncClient, assistant: Assistant, note_id: str
) -> None:
    runs = len(assistant.calls)
    context = (await now_shows(client))[SEEN]
    assert (await answer(client, "archive", **context)).status_code == 200
    for days in (1, 7, 30, 365):
        Clock.move_to(ten_in(days))
        assert await now_shows(client) == {}
    assert len(assistant.calls) == runs
    assert await note_holds(client, note_id) == [CARD]


async def wish_until_the_question(client: httpx.AsyncClient, floppy: Floppy) -> str:
    week = ten_in(7)
    note_id = await step_1_the_owner_writes_what_they_want_to_see(client)
    await step_2_it_is_put_in_floppy_as_want_to_watch(client, floppy, note_id, week)
    await step_3_a_week_later_now_asks_whether_they_have_seen_it(client, week)
    return note_id


async def test_dune_3_they_have_seen_it(
    home: httpx.AsyncClient, floppy: Floppy, vault: Path
) -> None:
    note_id = await wish_until_the_question(home, floppy)
    await step_4_if_they_have_it_asks_what_they_thought_at_once(home, floppy)
    await step_4_marks_it_as_watched_with_the_rating_and_keeps_the_review(
        home, floppy, vault, note_id
    )


async def test_dune_3_not_yet(home: httpx.AsyncClient, floppy: Floppy) -> None:
    note_id = await wish_until_the_question(home, floppy)
    await step_4_if_not_yet_it_asks_again_later(home, floppy, note_id)


async def test_dune_3_dismissed(
    home: httpx.AsyncClient, floppy: Floppy, assistant: Assistant
) -> None:
    note_id = await wish_until_the_question(home, floppy)
    await step_4_dismiss_drops_it_for_good(home, assistant, note_id)


async def test_dune_3_when_no_name_is_found_the_note_says_so(
    home: httpx.AsyncClient, floppy: Floppy, assistant: Assistant
) -> None:
    floppy.search, assistant.knows = DUNES, "Dune Messiah"
    note_id = await step_1_the_owner_writes_what_they_want_to_see(home)
    said = await note_says(home, note_id)
    assert floppy.posted() == [] and len(said) == 3
    assert said[0].startswith("Nothing in Floppy is called Dune 3: the closest are")
    assert said[1].startswith("Nothing in Floppy is called Dune Messiah: the closest are")


async def test_dune_3_by_the_name_the_catalog_gives_it(
    home: httpx.AsyncClient, floppy: Floppy, assistant: Assistant
) -> None:
    floppy.search, assistant.knows = DUNES, "Dune: Part Three"
    week = ten_in(7)
    note_id = await step_1_the_owner_writes_what_they_want_to_see(home)
    assert in_floppy(floppy) == [(0, None)]
    assert [body["media_id"] for _, body in floppy.posted()] == ["1170608"]
    assert await note_says(home, note_id) == [
        "Added Dune: Part Three (2026) to your Floppy list of what to watch, from Dune 3",
        asks_again(week),
    ]
    await step_3_a_week_later_now_asks_whether_they_have_seen_it(home, week)
    await says(home, SEEN, YES)
    await says(home, THOUGHT, REVIEW)
    assert in_floppy(floppy) == [(3, 9)]
    assert "Marked Dune: Part Three (2026) as watched in Floppy, from Dune 3" in await note_says(
        home, note_id
    )
