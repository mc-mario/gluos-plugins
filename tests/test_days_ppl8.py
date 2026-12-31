"""The colour of your days (PPL.8, mc-mario/gluos#3138): the month as one band of its days, each the
colour of what was written that day, and the year under it, in an HTML widget on Home.

Against a real database: a month, a day with its page, a day with something left to write, a day
of only tags and an empty month; the rule of a day by itself, with the tags' colours from the
cases both apps run; and the widget opened by the widget try, as the assistant's try opens it."""

import json
import re
import runpy
import sqlite3
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from glueos.domain import day_page, objects, pulse
from glueos.plugins import runtime, widget_try
from glueos.policy import Policy
from tests.conftest import CORE
from tests.test_page_text_chk5 import BROWSER, needs_browser

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
FOLDER = PLUGINS / "days"
RULE = runpy.run_path(str(FOLDER / "handler.py"))
CARD = "plugin:days:month"
MADRID = ZoneInfo("Europe/Madrid")
NOON = datetime(2026, 12, 31, 12, tzinfo=MADRID)  # the last day of the year
CRON = {"type": "cron", "expr": "5 0 * * *"}
SAVED = {"type": "on_object_saved", "kinds": ["note"]}
ARCHIVED = {"type": "on_object_archived", "kinds": ["note"]}
# the colours their names give (schemas/vectors/rules/tag-colours.json)
CINE, CASA, VIAJE, IDEAS, READING = "red", "orange", "yellow", "green", "purple"


class Clock(datetime):
    """The runs the app starts itself (turning the plugin on, a press) take ``now`` from here."""

    at = NOON

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls.at.astimezone(tz)


@pytest.fixture
async def home(
    make_client: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(runtime, "datetime", Clock)
    async with make_client(
        GLUEOS_PLUGINS_DIR=str(PLUGINS), GLUEOS_TIMEZONE="Europe/Madrid"
    ) as client:
        yield client


async def turn_on(client: httpx.AsyncClient) -> None:
    done = await client.post("/api/v1/plugins/days/enable", json={"config": {}})
    assert done.status_code == 204, done.text


def run(conn: sqlite3.Connection, trigger: dict[str, Any], payload: Any = None,
        at: datetime = NOON) -> Any:  # fmt: skip
    result, _published = runtime.run_plugin(
        conn, "days", trigger, payload or {},
        plugins_dir=PLUGINS, policy=Policy(timezone=MADRID), at=at.astimezone(UTC),
    )  # fmt: skip
    return result


def note(conn: sqlite3.Connection, day: str, text: str, hour: int = 10, **more: Any) -> str:
    """A note of the owner's written on ``day`` (Madrid), its tags from its words."""
    doc = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    made = objects.create_object(conn, kind="note", blocks=doc, **more)
    stamp = datetime.fromisoformat(f"{day}T{hour:02}:00").replace(tzinfo=MADRID).astimezone(UTC)
    iso = stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    with conn:
        conn.execute(
            "UPDATE objects SET created_at = ?, updated_at = ? WHERE id = ?", (iso, iso, made.id)
        )
    return made.id


def card(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT json(a2ui_components), json(a2ui_data) FROM surfaces WHERE surface_id = ?",
        (CARD,),
    ).fetchone()
    components, data = json.loads(row[0]), json.loads(row[1])
    (html,) = [c for c in components if c["component"] == "Html"]
    assert html["widget"] == "month" and html["data"] == {"@path": "/days"}
    return data["days"]


def day(drawn: dict[str, Any], n: int) -> dict[str, Any]:
    return drawn["month"]["days"][n - 1]


WORDS = " ".join(["word"] * 60)  # a note's worth: the middle strength
MANY = " ".join(["word"] * 320)  # a lot


# --- the rule -------------------------------------------------------------------------------------


def test_a_tag_takes_the_colour_its_name_gives_in_both_apps() -> None:
    cases = json.loads((CORE / "schemas/vectors/rules/tag-colours.json").read_text())["cases"]
    assert cases
    for case in cases:
        assert RULE["tag_colour"](case["input"]) == RULE["SIX"][int(case["expected"]) - 1], case


def test_a_day_takes_the_colour_that_weighs_most_stronger_the_more_was_written() -> None:
    colour = RULE["day_colour"]
    assert colour([]) is None  # nothing: the track
    assert colour([{"words": 3, "tags": []}]) == {"c": "grey", "k": 38}  # words with no tag
    assert colour([{"words": 1, "tags": ["cine"]}]) == {"c": CINE, "k": 38}  # only a tag
    # the long note's tag outweighs two short ones; strength from all the words of the day
    day = [{"words": 10, "tags": ["cine"]}, {"words": 10, "tags": ["cine"]},
           {"words": 80, "tags": ["casa"]}]  # fmt: skip
    assert colour(day) == {"c": CASA, "k": 52}
    assert colour([{"words": 320, "tags": ["viaje", "ideas"]}]) == {"c": VIAJE, "k": 70}  # a tie
    assert [RULE["strength"](w) for w in (0, 49, 50, 299, 300)] == [38, 38, 52, 52, 70]


# --- the card -------------------------------------------------------------------------------------


async def test_a_month_is_one_band_of_its_days_and_the_year_under_it(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    note(conn, "2026-12-01", f"Plan for December #ideas {WORDS}")
    note(conn, "2026-12-08", f"Work notes #casa {MANY}")
    note(conn, "2026-12-08", "And a film #cine", hour=21)
    note(conn, "2026-12-20", "Untagged words, a few of them")
    note(conn, "2026-03-04", f"Spring #reading {MANY}")
    note(conn, "2026-03-05", "Spring again #reading")
    note(conn, "2025-12-24", "Last year #cine")  # not this year: not kept
    await turn_on(home)
    drawn = card(conn)
    month, year = drawn["month"], drawn["year"]
    assert (month["name"], len(month["days"]), year["name"]) == ("December", 31, "2026")
    assert day(drawn, 1)["colour"] == {"c": IDEAS, "k": 52}
    assert day(drawn, 1)["says"].startswith("1 Dec · Plan for December word")
    assert day(drawn, 8)["colour"] == {"c": CASA, "k": 70}
    assert day(drawn, 20)["colour"] == {"c": "grey", "k": 38}
    assert day(drawn, 2)["colour"] is None and day(drawn, 2)["says"] == "2 Dec · Nothing written"
    assert day(drawn, 31)["today"] and not any(day(drawn, n)["today"] for n in range(1, 31))
    assert not any(d.get("ahead") for d in month["days"])  # the last day: none ahead
    assert month["aside"] == "Last day" and year["aside"] == "2027 starts tomorrow"
    assert [m["colour"] and m["colour"]["c"] for m in year["months"]] == [
        None, None, READING, None, None, None, None, None, None, None, None, CASA
    ]  # fmt: skip
    assert year["months"][11]["says"] == "December · #casa"
    assert year["months"][0]["says"] == "January · Nothing written"
    # no count of notes anywhere it says
    said = json.dumps(drawn)
    assert not re.search(r"\b\d+ notes?\b", said)
    kept = conn.execute("SELECT count(*) FROM plugin_records WHERE plugin_id = 'days'"
                        " AND collection = 'notes'").fetchone()[0]  # fmt: skip
    assert kept == 6


async def test_a_year_of_more_notes_than_one_read_holds_is_all_counted(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await turn_on(home)
    for m in range(1, 12):
        for k in range(6):
            note(conn, f"2026-{m:02}-{3 + 2 * k:02}", f"Notes #job {WORDS}")
    run(conn, CRON)
    months = card(conn)["year"]["months"]
    assert [m["colour"] for m in months[:11]] == [{"c": "cyan", "k": 66}] * 11
    assert months[11]["colour"] is None


async def test_a_day_ahead_is_drawn_ahead_and_cannot_be_opened(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await turn_on(home)
    mid = datetime(2026, 11, 10, 12, tzinfo=MADRID)
    run(conn, CRON, at=mid)
    drawn = card(conn)
    assert drawn["month"]["name"] == "November" and len(drawn["month"]["days"]) == 30
    assert day(drawn, 10)["today"] and not day(drawn, 10).get("ahead")
    assert day(drawn, 11) == {"day": "2026-11-11", "ahead": True, "says": "11 Nov"}
    assert drawn["month"]["aside"] == "" and drawn["year"]["aside"] == ""
    assert [m["ahead"] for m in drawn["year"]["months"]] == [False] * 11 + [True]
    said = run(conn, {"type": "action", "id": "open-day"}, {"day": "2026-11-12"}, at=mid)
    assert said == {"done": "That day has not come yet"}


async def test_a_day_with_its_page_has_a_dot_says_it_and_opens_it(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await turn_on(home)
    space = conn.execute("SELECT id FROM spaces ORDER BY position LIMIT 1").fetchone()[0]
    words = {"version": 1, "blocks": [{"id": "p1", "type": "markdown", "text": "Bike ride #ideas"}]}
    written, _ = day_page.write(conn, space, date(2026, 12, 4), tz=MADRID, blocks=words)
    run(conn, CRON)
    drawn = card(conn)
    assert day(drawn, 4)["page"] and not day(drawn, 3)["page"]
    assert day(drawn, 4)["says"] == "4 Dec · Bike ride · Page of the day"
    assert day(drawn, 4)["colour"]["c"] == IDEAS
    opened = run(conn, {"type": "action", "id": "open-day"}, {"day": "2026-12-04"})
    assert opened == {"open": written.page.id}
    # a day with no page opens Notes on that day
    assert run(conn, {"type": "action", "id": "open-day"}, {"day": "2026-12-03"}) == {
        "open": "day",
        "day": "2026-12-03",
    }
    for wrong in ({"day": "2026-02-31"}, {"day": "../x"}, {}, None):
        assert "done" in run(conn, {"type": "action", "id": "open-day"}, wrong)


async def test_a_day_with_something_left_to_write_has_an_amber_dot(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    retro = note(conn, "2026-12-30", "Write the December retro")
    pulse.schedule(conn, retro, "anchored_close", 3600, NOON.astimezone(UTC) - timedelta(hours=2))
    await turn_on(home)
    drawn = card(conn)
    assert day(drawn, 31)["due"] and not day(drawn, 30)["due"]
    assert day(drawn, 31)["says"] == "31 Dec · Write the December retro · To write"
    assert day(drawn, 31)["colour"] is None  # written on the 30th: today has nothing of its own
    assert day(drawn, 30)["colour"] == {"c": "grey", "k": 38}
    assert drawn["month"]["aside"] == "Write the December retro, to write"


async def test_a_day_of_only_tags_takes_their_colour_at_its_lightest(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    note(conn, "2026-12-12", "#cine")
    await turn_on(home)
    drawn = card(conn)
    assert day(drawn, 12)["colour"] == {"c": CINE, "k": 38}
    assert day(drawn, 12)["says"] == "12 Dec · cine"


async def test_an_empty_month_is_the_track_and_still_drawn(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await turn_on(home)
    drawn = card(conn)
    assert all(
        d["colour"] is None and not d["page"] and not d["due"] for d in drawn["month"]["days"]
    )
    assert all(m["colour"] is None for m in drawn["year"]["months"])
    assert day(drawn, 31)["says"] == "31 Dec · Nothing written"


async def test_a_save_changes_its_day_and_archiving_or_deleting_takes_it_out(
    home: httpx.AsyncClient, conn: sqlite3.Connection
) -> None:
    await turn_on(home)
    assert run(conn, CRON) == {"month": "December", "drawn": True}  # the night draws again
    fresh = note(conn, "2026-12-29", "A walk #viaje")
    saved = {"type": "on_object_saved", "object_id": fresh, "kind": "note"}
    assert run(conn, SAVED, saved) == {"month": "December", "drawn": True}
    assert day(card(conn), 29)["colour"] == {"c": VIAJE, "k": 38}
    assert run(conn, SAVED, saved) is None  # nothing new: nothing drawn
    objects.update_object(conn, fresh, archived=True, actor="human")
    gone = {"type": "on_object_archived", "object_id": fresh, "kind": "note"}
    run(conn, ARCHIVED, gone)
    assert day(card(conn), 29)["colour"] is None
    other = note(conn, "2026-12-28", "Kept #casa")
    run(conn, CRON)
    assert day(card(conn), 28)["colour"]["c"] == CASA
    with conn:  # gone while the plugin was not listening: the night's walk drops it
        conn.execute("DELETE FROM objects WHERE id = ?", (other,))
    run(conn, CRON)
    assert day(card(conn), 28)["colour"] is None


async def test_the_page_uses_only_tokens_and_reaches_nothing(home: httpx.AsyncClient) -> None:
    page = (FOLDER / "month.html").read_text()
    assert not re.search(r"https?://|fetch\(|localStorage|@import|url\(", page)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", page), "colours are tokens"
    assert 'glu.act("open-day"' in page
    (view,) = [p for p in (await home.get("/api/v1/plugins")).json() if p["id"] == "days"]
    assert view["widget_problems"] == []
    (block,) = view["home_blocks"]
    assert (block["surface_id"], block["column"], block["show"]) == (CARD, "side", "always")


@needs_browser
async def test_the_widget_try_finds_nothing_wrong(
    home: httpx.AsyncClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    if BROWSER is not None:
        monkeypatch.setenv("GLUEOS_BROWSER", BROWSER)
    note(conn, "2026-12-08", f"Work notes #casa {MANY}")
    await turn_on(home)
    manifest = json.loads((FOLDER / "plugin.json").read_text())
    (tried,) = widget_try.look(FOLDER, manifest, [{"widget": "month", "data": card(conn)}])
    assert tried.opened and tried.faults == [], tried
