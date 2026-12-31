"""PPL.9: the weekly review shows its week in the colour of its days (mc-mario/gluos#3138).

The Week screen's first section is an HTML widget of seven cells, Monday to Sunday, each the colour
of its day by the rule of the ``days`` plugin (PPL.8): the colour of its notes' tags, stronger the
more was written. Both plugins carry the rule (plugins cannot import each other) and both run the
same table of cases, ``fixtures/day-colours.json``, so a drift in either copy fails a test. Against
a real database: a week across two months, a day with its page, a day with something left to write,
the days to come, the press that opens a day, and the widget as the assistant's try opens it."""

import json
import re
import runpy
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos import db
from glueos.domain import day_page, objects, pulse
from glueos.plugins import registry, runtime, widget_try
from glueos.policy import Policy
from glueos.validation import validate_surface
from tests.conftest import CORE
from tests.test_page_text_chk5 import BROWSER, needs_browser

Client = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]
PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
FOLDER = PLUGINS / "weekly-review"
RULE = runpy.run_path(str(FOLDER / "handler.py"))
SHARED = json.loads((Path(__file__).parent / "fixtures/day-colours.json").read_text())
MADRID = ZoneInfo("Europe/Madrid")
THURSDAY = datetime(2026, 12, 31, 12, tzinfo=MADRID)  # the week of Mon 28 Dec to Sun 3 Jan
SUNDAY = datetime(2027, 1, 3, 20, tzinfo=MADRID)
SECTION = "plugin:weekly-review:screen:week:colours"
# the colours their names give (schemas/vectors/rules/tag-colours.json)
CINE, CASA, VIAJE, IDEAS = "red", "orange", "yellow", "green"
FEW = " ".join(["word"] * 60)  # a note's worth: the middle strength
MANY = " ".join(["word"] * 320)  # a lot


def manifest() -> dict[str, Any]:
    return json.loads((FOLDER / "plugin.json").read_text())


def handle(conn: sqlite3.Connection, trigger: dict[str, Any], at: datetime = THURSDAY,
           payload: Any = None) -> Any:  # fmt: skip
    caps = frozenset(manifest()["capabilities"])
    ctx = runtime.PluginContext(conn, "weekly-review", caps, {}, Policy(timezone=MADRID), at)
    return RULE["handle"](ctx, trigger, payload or {})


def refresh() -> dict[str, Any]:
    return [t for t in manifest()["triggers"] if t["type"] == "cron"][1]


def press(conn: sqlite3.Connection, payload: Any, at: datetime = THURSDAY) -> Any:
    return handle(conn, {"type": "action", "id": "open-day"}, at, payload)


def note(conn: sqlite3.Connection, day: str, text: str, hour: int = 10, **more: Any) -> str:
    """A note of the owner's written on ``day`` (Madrid), its tags from its words."""
    doc = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    made = objects.create_object(conn, kind="note", blocks=doc, **more)
    stamp = datetime.fromisoformat(f"{day}T{hour:02}:00").replace(tzinfo=MADRID).astimezone(UTC)
    iso = stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db.transaction(conn):
        conn.execute(
            "UPDATE objects SET created_at = ?, updated_at = ? WHERE id = ?", (iso, iso, made.id)
        )
    return made.id


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    registry.install(conn, manifest())
    registry.enable(conn, "weekly-review")
    return conn


def week(conn: sqlite3.Connection) -> dict[str, Any]:
    """The widget's data as the screen holds it, the surface checked against the catalog."""
    row = conn.execute(
        "SELECT json(a2ui_components), json(a2ui_data) FROM surfaces WHERE surface_id = ?",
        (SECTION,),
    ).fetchone()
    components, data = json.loads(row[0]), json.loads(row[1])
    assert validate_surface({"slot": "screen", "components": components}) == []
    assert components[0] == {"id": "root", "component": "Column", "children": ["week"]}
    (html,) = [c for c in components if c["component"] == "Html"]
    assert html["widget"] == "week" and html["data"] == {"@path": "/week"}
    return data["week"]


def cell(drawn: dict[str, Any], day: int) -> dict[str, Any]:
    (found,) = [c for c in drawn["days"] if c["day"].endswith(f"-{day:02}")]
    return found


# --- the rule -------------------------------------------------------------------------------------


def test_its_rule_is_the_one_the_days_plugin_runs_on_the_same_cases() -> None:
    days = runpy.run_path(str(PLUGINS / "days" / "handler.py"))
    assert SHARED["days"] and SHARED["strength"]
    for case in SHARED["days"]:
        assert RULE["day_colour"](case["notes"]) == case["expected"], case["name"]
        assert days["day_colour"](case["notes"]) == case["expected"], case["name"]
    for case in SHARED["strength"]:
        assert RULE["strength"](case["words"]) == case["expected"], case
        assert days["strength"](case["words"]) == case["expected"], case


def test_a_tag_takes_the_colour_its_name_gives_in_both_apps() -> None:
    cases = json.loads((CORE / "schemas/vectors/rules/tag-colours.json").read_text())["cases"]
    assert cases
    for case in cases:
        assert RULE["tag_colour"](case["input"]) == RULE["SIX"][int(case["expected"]) - 1], case


# --- the week -------------------------------------------------------------------------------------


def test_a_week_across_two_months_is_seven_cells_each_the_colour_of_its_day(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    note(conn, "2026-12-28", f"Big walk with Ana #viaje {MANY}")
    note(conn, "2026-12-28", "And a film #cine", hour=21)
    note(conn, "2026-12-29", "Untagged words, a few of them")
    note(conn, "2026-12-27", f"Last week's #casa {MANY}")  # Sunday before: not this week's
    handle(conn, refresh())
    drawn = week(conn)
    assert (drawn["name"], drawn["aside"]) == ("This week", "28 Dec – 3 Jan")
    assert [c["day"] for c in drawn["days"]] == [
        "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
        "2027-01-01", "2027-01-02", "2027-01-03",
    ]  # fmt: skip
    assert [c["name"] for c in drawn["days"]] == [
        "Mon 28", "Tue 29", "Wed 30", "Thu 31", "Fri 1", "Sat 2", "Sun 3"
    ]  # fmt: skip
    assert cell(drawn, 28)["colour"] == {"c": VIAJE, "k": 70}
    assert cell(drawn, 28)["says"].startswith("Mon 28 Dec · Big walk with Ana")
    assert cell(drawn, 29)["colour"] == {"c": "grey", "k": 38}
    assert cell(drawn, 30)["colour"] is None  # nothing written: the track
    assert cell(drawn, 30)["says"] == "Wed 30 Dec · Nothing written"
    assert cell(drawn, 31)["today"] and not any(c.get("today") for c in drawn["days"][:3])
    assert [bool(c.get("ahead")) for c in drawn["days"]] == [False] * 4 + [True] * 3
    # no count of notes, no tick, anywhere the week says
    said = json.dumps(drawn)
    assert not re.search(r"\b\d+ notes?\b", said)
    assert "count" not in said and "ticks" not in said


def test_the_week_turns_into_the_new_month_and_nothing_is_left_ahead(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    note(conn, "2026-12-31", f"Last night of the year #ideas {FEW}")
    note(conn, "2027-01-01", f"A new year #casa {FEW}")
    note(conn, "2027-01-03", "Sunday #cine")
    handle(conn, refresh(), at=SUNDAY)
    drawn = week(conn)
    assert drawn["aside"] == "28 Dec – 3 Jan"
    assert cell(drawn, 31)["colour"] == {"c": IDEAS, "k": 52}
    assert cell(drawn, 1)["colour"] == {"c": CASA, "k": 52}  # a day of January, this week's
    assert cell(drawn, 3)["colour"] == {"c": CINE, "k": 38} and cell(drawn, 3)["today"]
    assert not any(c.get("ahead") for c in drawn["days"])


def test_a_week_inside_one_month_says_its_span_short(installed: sqlite3.Connection) -> None:
    handle(installed, refresh(), at=datetime(2026, 12, 9, 10, tzinfo=MADRID))
    assert week(installed)["aside"] == "7 – 13 Dec"


def test_a_day_with_its_page_has_a_dot_and_says_it(installed: sqlite3.Connection) -> None:
    conn = installed
    space = conn.execute("SELECT id FROM spaces ORDER BY position LIMIT 1").fetchone()[0]
    words = {"version": 1, "blocks": [{"id": "p1", "type": "markdown", "text": "Bike ride #ideas"}]}
    day_page.write(conn, space, date(2026, 12, 30), tz=MADRID, blocks=words)
    handle(conn, refresh())
    drawn = week(conn)
    assert cell(drawn, 30)["page"] and not cell(drawn, 29)["page"]
    assert cell(drawn, 30)["says"] == "Wed 30 Dec · Bike ride · Page of the day"
    assert cell(drawn, 30)["colour"]["c"] == IDEAS  # the page's own words and tag count


def test_a_day_with_something_left_to_write_has_an_amber_edge(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    retro = note(conn, "2026-12-30", "Write the December retro")
    pulse.schedule(
        conn, retro, "anchored_close", 3600, THURSDAY.astimezone(UTC) - timedelta(hours=2)
    )
    handle(conn, refresh())
    drawn = week(conn)
    assert cell(drawn, 31)["due"] and not cell(drawn, 30)["due"]
    assert cell(drawn, 31)["says"] == "Thu 31 Dec · Write the December retro · To write"
    assert cell(drawn, 31)["colour"] is None  # written on the 30th: today has nothing of its own
    assert cell(drawn, 30)["colour"] == {"c": "grey", "k": 38}
    assert not any(c.get("due") for c in drawn["days"][4:])  # nothing due is ahead


def test_the_days_to_come_are_drawn_ahead_empty_and_cannot_be_opened(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    handle(conn, refresh())
    ahead = week(conn)["days"][4:]
    assert ahead == [
        {"day": "2027-01-01", "name": "Fri 1", "ahead": True, "says": "Fri 1 Jan"},
        {"day": "2027-01-02", "name": "Sat 2", "ahead": True, "says": "Sat 2 Jan"},
        {"day": "2027-01-03", "name": "Sun 3", "ahead": True, "says": "Sun 3 Jan"},
    ]  # no colour, no page, no edge: only the outline the page draws
    assert press(conn, {"day": "2027-01-02"}) == {"done": "That day has not come yet"}


def test_an_empty_week_is_the_track_and_still_drawn(installed: sqlite3.Connection) -> None:
    handle(installed, refresh())
    gone = week(installed)["days"][:4]
    assert all(c["colour"] is None and not c["page"] and not c["due"] for c in gone)
    assert all(c["says"].endswith("Nothing written") for c in gone)


def test_a_note_edited_this_week_but_made_before_it_is_not_this_weeks(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    old = note(conn, "2026-12-10", f"From a fortnight ago #casa {MANY}")
    stamp = THURSDAY.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with db.transaction(conn):  # edited since, as a pulse or a save would
        conn.execute("UPDATE objects SET updated_at = ? WHERE id = ?", (stamp, old))
    handle(conn, refresh())
    assert all(c["colour"] is None for c in week(conn)["days"][:4])


def test_the_screens_other_sections_and_the_model_are_as_they_were(
    installed: sqlite3.Connection,
) -> None:
    conn = installed
    assert handle(conn, refresh()) is None  # the refresh cron only fills the screen
    rows = conn.execute(
        "SELECT surface_id FROM surfaces WHERE slot = 'screen' AND producer = ?",
        ("plugin:weekly-review",),
    ).fetchall()
    assert sorted(r[0].rsplit(":", 1)[1] for r in rows) == [
        "colours", "days", "numbers", "open", "past"
    ]  # fmt: skip
    assert [s["id"] for s in manifest()["screens"][0]["sections"]][0] == "colours"


# --- pressing a day -------------------------------------------------------------------------------


def test_pressing_a_day_opens_its_page_or_notes_on_that_day(installed: sqlite3.Connection) -> None:
    conn = installed
    space = conn.execute("SELECT id FROM spaces ORDER BY position LIMIT 1").fetchone()[0]
    words = {"version": 1, "blocks": [{"id": "p1", "type": "markdown", "text": "Bike ride"}]}
    written, _ = day_page.write(conn, space, date(2026, 12, 30), tz=MADRID, blocks=words)
    assert press(conn, {"day": "2026-12-30"}) == {"open": written.page.id}
    assert press(conn, {"day": "2026-12-29"}) == {"open": "day", "day": "2026-12-29"}
    assert press(conn, {"day": "2026-12-31"}) == {"open": "day", "day": "2026-12-31"}  # today
    for wrong in ({"day": "2026-02-31"}, {"day": "../x"}, {"day": 3}, {}, None):
        assert "done" in press(conn, wrong), wrong


def test_the_press_is_a_handler_only_action_nothing_the_bar_lists() -> None:
    (action,) = [t for t in manifest()["triggers"] if t.get("id") == "open-day"]
    assert action == {"type": "action", "id": "open-day", "command": False, "handler_only": True}
    assert "day:page" in manifest()["capabilities"]
    assert manifest()["requires"]["gluos"] == ">=1.5.0 <2.0.0"  # {"open": "day"} is API 1.5.0


# --- the widget -----------------------------------------------------------------------------------


@pytest.fixture
async def app(make_client: Client) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS), GLUEOS_TIMEZONE="Europe/Madrid") as c:
        yield c


async def test_the_page_uses_only_tokens_and_reaches_nothing(app: httpx.AsyncClient) -> None:
    page = (FOLDER / "week.html").read_text()
    assert not re.search(r"https?://|fetch\(|localStorage|@import|url\(", page)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", page), "colours are tokens"
    assert 'glu.act("open-day"' in page
    (view,) = [p for p in (await app.get("/api/v1/plugins")).json() if p["id"] == "weekly-review"]
    assert view["widget_problems"] == []


@needs_browser
async def test_the_widget_try_finds_nothing_wrong(
    installed: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    if BROWSER is not None:
        monkeypatch.setenv("GLUEOS_BROWSER", BROWSER)
    conn = installed
    note(conn, "2026-12-28", f"Big walk #viaje {MANY}")
    handle(conn, refresh())
    (tried,) = widget_try.look(FOLDER, manifest(), [{"widget": "week", "data": week(conn)}])
    assert tried.opened and tried.faults == [], tried
