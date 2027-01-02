"""PPL.7: a Steam game's card in a note, from the ``@`` menu or from the assistant.

The repo's real plugin, database, app and runtime. The only fake is the outbound HTTP call
(``urllib.request.urlopen``): the small Steam world of ``test_steam_ppl6``, given a library with
names and hours and the achievements a game has locked as well as unlocked. No test touches the
network, and none has a real key.
"""

import itertools
import json
import socket
import sqlite3
import time
import urllib.request
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import JsonValue

from glueos import agentic, validation
from glueos.domain import objects, plugin_blocks, surfaces, tool_cards
from glueos.plugins import runtime
from glueos.policy import Policy
from tests.test_plugins import MakeClient
from tests.test_steam_ppl6 import (
    ACHIEVEMENTS,
    APPS,
    ICONS,
    KEY,
    OWNED,
    POE,
    SCHEMA,
    SHARES,
    SPYRO,
    WALK,
    World,
    everything,
)

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, VIEW = "steam", "game"
OBJECTS, MENTIONS = "/api/v1/objects", "/api/v1/plugins/mentions"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "17 */4 * * *"}
BLOCK: dict[str, JsonValue] = {"type": "block"}
NOW = datetime.now(UTC).replace(microsecond=0)
MENTION: dict[str, JsonValue] = {"type": "mentions"}
CONFIG = {"api_key": KEY, "profile": "76561198000000001"}
HEADER = "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/header.jpg"
STORE = "https://store.steampowered.com/app/{}"
BIG_AMBITIONS, PORTAL = 1331550, 400
BLOCKS = itertools.count(1)  # a block id is unique, as a real one is: surfaces are named by it
ZONE = Policy().timezone


def ago(**delta: float) -> int:
    return int((NOW - timedelta(**delta)).timestamp())


def said(stamp: int) -> str:
    day = datetime.fromtimestamp(stamp, UTC).astimezone(ZONE)
    text = f"{day.day} {day.strftime('%b')}"
    return text if day.year == NOW.astimezone(ZONE).year else f"{text} {day.year}"


class Library(World):
    """The world of PPL.6 with the owner's whole library, and each game's locked achievements."""

    def __init__(self) -> None:
        super().__init__()
        self.owned: list[dict[str, Any]] | None = [
            {"appid": WALK, "name": "Big Walk", "playtime_forever": 570,
             "rtime_last_played": ago(days=3), "img_icon_url": "a" * 40},
            {"appid": POE, "name": "Path of Exile 2", "playtime_forever": 7000,
             "rtime_last_played": ago(days=1), "img_icon_url": ICONS[POE]},
            {"appid": BIG_AMBITIONS, "name": "Big Ambitions", "playtime_forever": 24},
            {"appid": SPYRO, "name": "Spyro™ Reignited Trilogy", "playtime_forever": 900,
             "rtime_last_played": ago(days=40)},
            {"appid": PORTAL, "name": "Portal", "playtime_forever": 0},
        ]  # fmt: skip
        self.unlocked = {  # no game of the PPL.6 world is left in it: this one is Big Walk's
            (ME, WALK): [
                ("SUMMIT", "To the Summit", ago(days=2)),
                ("FOG", "Together in the Fog", ago(days=2)),
                ("STEADY", "Steady Steps", ago(days=3)),
                ("COMPASS", "No Compass", ago(days=3)),
            ],
            (ME, POE): [],
            (ME, BIG_AMBITIONS): [],
        }  # fmt: skip
        self.locked = {WALK: [("TOP", "The Top"), ("ALL", "Everything")]}
        self.shares = {"SUMMIT": "4.1", "FOG": 31.0, "STEADY": "18.0", "COMPASS": 7.3, "TOP": 1.2}
        self.no_stats = {BIG_AMBITIONS, PORTAL}  # Steam answers 400: the game has no stats
        self.no_achievements = {POE}  # stats, but not one achievement

    def on_IPlayerService_GetOwnedGames_v1(self, q: dict[str, str]) -> Any:
        assert q["include_appinfo"] == "1"
        if self.owned is None:
            return {"response": {}}  # what Steam sends when the game details are private
        return {"response": {"game_count": len(self.owned), "games": self.owned}}

    def on_ISteamUserStats_GetPlayerAchievements_v1(self, q: dict[str, str]) -> Any:
        app = int(q["appid"])
        if app in self.no_stats:
            return super().on_ISteamUserStats_GetPlayerAchievements_v1({**q, "appid": "1"})
        if app in self.no_achievements:
            return {"playerstats": {"steamID": q["steamid"], "gameName": "g", "success": True}}
        rows = [
            {"apiname": a, "achieved": 1, "unlocktime": t, "name": n, "description": "d"}
            for a, n, t in self.unlocked.get((q["steamid"], app), [])
        ] + [
            {"apiname": a, "achieved": 0, "unlocktime": 0, "name": n, "description": "d"}
            for a, n in self.locked.get(app, [])
        ]  # fmt: skip
        return {"playerstats": {"steamID": q["steamid"], "gameName": "g", "achievements": rows}}


ME = "76561198000000001"


@pytest.fixture
def steam(monkeypatch: pytest.MonkeyPatch) -> Library:
    world = Library()
    monkeypatch.setattr(urllib.request, "urlopen", world)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("steam must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)
    return world


@pytest.fixture
async def client(
    conn: sqlite3.Connection,
    steam: Library,
    make_client: MakeClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    monkeypatch.setattr("glueos.marks.fetch", lambda *a, **k: None)  # the brand mark is fetched
    async with make_client() as started:
        on = await started.post(f"/api/v1/plugins/{ID}/enable", json={"config": CONFIG})
        assert on.status_code == 200, on.text  # and the settings are checked (PST.13)
        assert on.json()["check"]["ok"], on.text
        steam.log.clear()  # the check asked who the profile is: the tests count from here
        yield started


def run(conn: sqlite3.Connection, trigger: Any, payload: dict[str, Any] | None = None,
        at: datetime = NOW) -> Any:  # fmt: skip
    result, published = runtime.run_plugin(
        conn, ID, trigger, payload or {}, plugins_dir=PLUGINS, policy=Policy(), at=at
    )
    runtime.announce(published)
    return result


async def entries(client: httpx.AsyncClient, q: str) -> list[dict[str, Any]]:
    got = await client.get(MENTIONS, params={"q": q})
    assert got.status_code == 200, got.text
    offered = [p for p in got.json()["plugins"] if p["id"] == ID]
    return offered[0]["entries"] if offered else []


async def place(client: httpx.AsyncClient, *appids: int) -> str:
    """A note holding a game's card for each appid, as placing it from the menu writes it."""
    blocks = [
        {"id": f"b{next(BLOCKS)}", "type": "plugin_view", "plugin": ID, "view": VIEW,
         "label": "Big Walk", "params": {"appid": a}}
        for a in appids
    ]  # fmt: skip
    body = {"kind": "note", "title": "Big Walk con Ana: terminado",
            "blocks": {"version": 1, "blocks": blocks}}  # fmt: skip
    made = await client.post(OBJECTS, json=body)
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


def drawn(conn: sqlite3.Connection, note: str, nth: int = 0) -> dict[str, dict[str, Any]]:
    """The drawing of the note's ``nth`` block, by component id, as a surface that is valid."""
    doc: Any = objects.get_object(conn, note).blocks  # type: ignore[union-attr]
    block = doc["blocks"][nth]["id"]
    found = surfaces.list_surfaces(conn, slot=plugin_blocks.SLOT, target_object_id=note)
    (card,) = [s for s in found if s.surface_id == f"plugin:{ID}:object.block:{block}"]
    components = list(card.a2ui_components)
    assert validation.validate_surface({"slot": "object.block", "components": components}) == []
    return {c["id"]: c for c in components}


def kept(conn: sqlite3.Connection, collection: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT json(data) AS d FROM plugin_records WHERE plugin_id = ? AND collection = ?",
        (ID, collection),
    )
    return [json.loads(r["d"]) for r in rows]


# --- what the plugin declares ---


def test_it_declares_the_game_view_the_menu_the_tool_and_the_cron() -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    (view,) = manifest["views"]
    assert (view["id"], view["params_schema"]["required"]) == (VIEW, ["appid"])
    assert view["params_schema"]["properties"] == {
        "appid": {"type": "integer", "minimum": 1, "maximum": 2147483647}
    }
    triggers = manifest["triggers"]
    assert {"type": "mentions", "min_chars": 2, "lately": True} in triggers
    assert {"type": "block"} in triggers
    assert {"type": "cron", "expr": "17 */4 * * *"} in triggers
    (tool,) = [t for t in triggers if t["type"] == "tool"]
    assert tool["name"] == "game_card" and "read_only" not in tool  # a card is put in the note
    assert "surfaces:object.block" in manifest["capabilities"]
    assert not [c for c in manifest["capabilities"] if c.startswith(("external:", "network"))]
    assert manifest["mode"] == "deterministic" and manifest["version"] == "0.4.0"
    for host in (
        "api.steampowered.com",
        "cdn.cloudflare.steamstatic.com",
        "store.steampowered.com",
    ):
        assert host in manifest["description"]


# --- the @ menu ---


async def test_the_menu_offers_the_library_most_recently_played_first_each_with_its_card(
    client: httpx.AsyncClient, steam: Library
) -> None:
    everyone = await entries(client, "ig")  # inside Big Walk, Spyro Reignited, Big Ambitions
    assert [e["title"] for e in everyone] == [
        "Big Walk",
        "Spyro™ Reignited Trilogy",
        "Big Ambitions",
    ]  # the one played last first, the one never played last
    (walk, _, ambitions) = everyone
    assert walk["id"] == f"game:{WALK}"
    assert walk["place"] == {"label": "Place its card", "view": VIEW, "params": {"appid": WALK}}
    assert walk["image"] == f"{APPS}/{WALK}/{'a' * 40}.jpg"  # the square icon, not the header
    assert not ambitions.get("image")  # a game Steam names no icon for
    assert walk["subtitle"] == f"9.5 h · played on {said(ago(days=3))}"
    assert ambitions["subtitle"] == "24 min · in your library"
    (path,) = await entries(client, "path")
    assert path["subtitle"] == "116.7 h · played yesterday"
    assert (await entries(client, "portal"))[0]["subtitle"] == "Not played yet"


async def test_the_menu_puts_a_title_starting_with_the_words_before_one_played_more_lately(
    client: httpx.AsyncClient, steam: Library
) -> None:
    steam.owned = [
        {"appid": 1, "name": "Walking Dead", "playtime_forever": 5,
         "rtime_last_played": ago(days=1)},
        {"appid": 2, "name": "Big Walk", "playtime_forever": 5, "rtime_last_played": ago(days=9)},
        {"appid": 3, "name": "Walk", "playtime_forever": 5, "rtime_last_played": ago(days=30)},
    ]  # fmt: skip
    assert [e["title"] for e in await entries(client, "walk")] == [
        "Walk", "Walking Dead", "Big Walk",
    ]  # fmt: skip


async def test_the_menu_asks_steam_once_and_then_serves_the_kept_library(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    await entries(client, "bi")
    await entries(client, "big")
    await entries(client, "big w")
    assert steam.paths() == [OWNED]  # one call for three keystrokes
    assert len(kept(conn, "library")) == 1
    steam.log.clear()
    old = NOW + timedelta(hours=7)
    assert [e["title"] for e in run(conn, MENTION, {"q": "big"}, old)["entries"]] == [
        "Big Walk", "Big Ambitions",
    ]  # fmt: skip
    assert steam.paths() == [OWNED]  # a library older than six hours is read again


async def test_the_menu_is_at_most_five_games_and_waits_for_two_letters(
    client: httpx.AsyncClient, steam: Library
) -> None:
    steam.owned = [{"appid": 10 + i, "name": f"Game {i}", "playtime_forever": 60} for i in range(9)]
    assert len(await entries(client, "game")) == 5
    assert await entries(client, "g") == [] and steam.paths() == [OWNED]  # one letter: not asked


async def test_the_menu_says_in_words_when_the_game_details_are_private(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    steam.owned = None
    got = await client.get(MENTIONS, params={"q": "big"})
    assert got.status_code == 200 and [p["id"] for p in got.json()["plugins"]] == []
    health = conn.execute("SELECT * FROM source_health WHERE plugin_id = ?", (ID,)).fetchone()
    assert "game details aren't public" in dict(health)["last_error"]
    steam.owned = [{"appid": 1, "name": "Big Walk", "playtime_forever": 6}]
    steam.log.clear()
    assert [e["title"] for e in await entries(client, "big")] == []  # asked again only in minutes
    assert steam.paths() == []
    run(conn, MENTION, {"q": "big"}, NOW + timedelta(minutes=6))
    assert steam.paths() == [OWNED]
    assert KEY not in everything(conn)


async def test_a_menu_with_steam_down_is_quiet_and_serves_what_it_has(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    import urllib.error

    steam.fail[OWNED] = urllib.error.URLError("down")
    assert await entries(client, "big") == []  # nothing kept yet: nothing to offer, no stack
    del steam.fail[OWNED]
    assert [e["title"] for e in await entries(client, "big")] == ["Big Walk", "Big Ambitions"]
    steam.fail[OWNED] = urllib.error.URLError("down")
    stale = run(conn, MENTION, {"q": "big"}, NOW + timedelta(hours=9))
    assert [e["title"] for e in stale["entries"]] == ["Big Walk", "Big Ambitions"]


async def test_opened_in_the_bar_with_no_words_the_menu_offers_the_games_played_lately(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    lately = run(conn, MENTION, {"q": ""})["entries"]
    assert lately and len(lately) <= 5
    assert all("played" in e["subtitle"] for e in lately)  # never one not played yet
    assert lately[0]["title"] == "Path of Exile 2"  # played yesterday, the most recent
    assert lately[0]["place"]["view"] == VIEW
    steam.owned = [
        {"appid": 10 + i, "name": f"Game {i}", "playtime_forever": 60,
         "rtime_last_played": ago(days=i + 1)} for i in range(9)
    ]  # fmt: skip
    later = NOW + timedelta(hours=7)
    assert [e["title"] for e in run(conn, MENTION, {"q": ""}, later)["entries"]] == [
        f"Game {i}" for i in range(5)
    ]


async def test_with_no_words_a_private_library_or_steam_down_offers_nothing_quietly(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    import urllib.error

    steam.fail[OWNED] = urllib.error.URLError("down")
    assert run(conn, MENTION, {"q": ""}) == {"entries": []}
    del steam.fail[OWNED]
    steam.owned = None
    assert run(conn, MENTION, {"q": ""}) == {"entries": []}


# --- the card in a note ---


async def test_the_card_is_the_header_the_hours_the_meter_and_the_rarest_achievements(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    card = drawn(conn, await place(client, WALK))
    assert card["cover"]["url"] == HEADER.format(WALK) and card["cover"]["component"] == "Image"
    assert card["name"]["text"] == "Big Walk"
    assert card["facts"]["text"] == f"9.5 h played · last played on {said(ago(days=3))}"
    assert card["meter"] == {"id": "meter", "component": "Meter", "label": "Achievements",
                             "value": 4, "max": 6}  # fmt: skip
    row = card["rare_row"]
    assert (row["component"], row["overflow"]) == ("Row", "scroll")
    shown = [(card[f"{c}_name"]["text"], card[f"{c}_share"]["text"]) for c in row["children"]]
    assert shown == [  # the rarest of what is unlocked, rarest first; the locked "The Top" is not
        ("To the Summit", "4.1 %"), ("No Compass", "7.3 %"), ("Steady Steps", "18 %"),
        ("Together in the Fog", "31 %"),
    ]  # fmt: skip
    icon = card["r0_icon"]
    assert icon["url"].endswith(f"/apps/{WALK}/summit.jpg") and icon["variant"] == "smallFeature"
    assert card["open"]["address"] == STORE.format(WALK) and card["open_label"]["text"] == (
        "Open on Steam"
    )
    assert card["rare_title"]["text"] == "Your rarest achievements"
    assert {"url", "address"} >= {k for c in card.values() for k in c if "http" in str(c.get(k))}


async def test_a_game_without_achievements_has_the_card_without_the_meter_and_the_row(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    note = await place(client, BIG_AMBITIONS, POE)
    no_stats, no_list = drawn(conn, note, 0), drawn(conn, note, 1)
    for card in (no_stats, no_list):
        assert "meter" not in card and "rare_row" not in card and "rare" not in card
        assert card["none"]["text"] == "This game has no achievements."
        assert card["open"]["address"].startswith("https://store.steampowered.com/app/")
    assert no_stats["name"]["text"] == "Big Ambitions"
    assert no_stats["facts"]["text"] == "24 min played"  # a game Steam gives no last day for
    assert no_list["facts"]["text"] == "116.7 h played · last played yesterday"


async def test_a_game_with_none_unlocked_yet_and_one_not_in_the_library_say_so(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    steam.unlocked[(ME, WALK)] = []
    note = await place(client, WALK, 999)
    fresh, missing = drawn(conn, note, 0), drawn(conn, note, 1)
    assert fresh["meter"]["value"] == 0 and fresh["none"]["text"] == "You haven't unlocked any yet."
    assert "rare_row" not in fresh
    assert missing["note"]["text"] == "This game isn't in your Steam library."
    assert (
        "name" not in missing
        and "facts" not in missing
        and missing["cover"]["url"].endswith("/999/header.jpg")
    )
    assert steam.paths().count(ACHIEVEMENTS) == 1  # a game that is not owned is not asked about


async def test_private_game_details_leave_the_card_with_its_header_and_the_way_to_fix_it(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    steam.owned = None
    card = drawn(conn, await place(client, WALK))
    assert "game details aren't public" in card["note"]["text"] and card["note"]["tone"] == "failed"
    assert card["cover"]["url"] == HEADER.format(WALK) and "meter" not in card
    assert ACHIEVEMENTS not in steam.paths()


async def test_the_card_never_carries_the_key_and_reads_only_the_official_api(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    await place(client, WALK)
    assert KEY not in everything(conn)
    assert set(steam.paths()) <= {OWNED, ACHIEVEMENTS, SCHEMA, SHARES}  # World allows only GET


async def test_each_card_asks_steam_for_its_own_achievements_and_a_games_rarity_once_a_day(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    note = await place(client, WALK)
    assert steam.paths() == [OWNED, ACHIEVEMENTS, SCHEMA, SHARES]
    steam.log.clear()
    (block,) = objects.get_object(conn, note).blocks["blocks"]  # type: ignore[union-attr, index]
    asked = {"object_id": note, "block_id": block["id"], "view": VIEW, "params": block["params"]}
    run(conn, BLOCK, asked, NOW + timedelta(minutes=1))
    assert steam.paths() == [ACHIEVEMENTS]  # the library, schema and shares are kept
    assert [len(kept(conn, c)) for c in ("library", "apps")] == [1, 1]


# --- the cron ---


async def test_the_cron_draws_every_placed_card_again_from_what_steam_says_now(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    note = await place(client, WALK, WALK, BIG_AMBITIONS)
    other = await place(client, WALK)
    assert drawn(conn, note)["meter"]["value"] == 4
    steam.unlocked[(ME, WALK)].append(("TOP", "The Top", ago(minutes=5)))
    steam.owned[0]["playtime_forever"] = 700  # type: ignore[index]
    steam.log.clear()
    answer = run(conn, CRON, at=NOW + timedelta(hours=4))
    assert (answer["drew"], answer["kept"]) == (4, 0)
    for card in (drawn(conn, note, 0), drawn(conn, note, 1), drawn(conn, other)):
        assert card["meter"]["value"] == 5
        assert card["facts"]["text"].startswith("11.7 h played · last played ")
    assert card["rare_row"]["children"][0] == "r0"
    assert [card["r0_name"]["text"], card["r0_share"]["text"]] == ["The Top", "1.2 %"]
    assert steam.paths().count(OWNED) == 1  # one read of the library serves all four cards
    assert steam.paths().count(ACHIEVEMENTS) == 2  # and one of each game's achievements
    assert drawn(conn, note, 2)["none"]["text"] == "This game has no achievements."


async def test_a_card_steam_cannot_answer_for_keeps_its_drawing_and_the_cron_does_not_fail(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    import urllib.error

    note = await place(client, WALK)
    before = drawn(conn, note)
    steam.fail[ACHIEVEMENTS] = urllib.error.URLError("down")
    answer = run(conn, CRON, at=NOW + timedelta(hours=4))
    assert (answer["drew"], answer["kept"]) == (0, 1)
    assert drawn(conn, note) == before


async def test_when_steam_says_slow_down_the_cron_asks_nothing_more_for_half_an_hour(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    from tests.test_steam_ppl6 import Refused

    note = await place(client, WALK, SPYRO)
    steam.fail[ACHIEVEMENTS] = Refused(429)
    steam.log.clear()
    answer = run(conn, CRON, at=NOW + timedelta(hours=4))
    assert (answer["drew"], answer["kept"]) == (0, 2)
    assert steam.paths().count(ACHIEVEMENTS) == 1  # the second card was not even tried
    del steam.fail[ACHIEVEMENTS]
    steam.log.clear()
    assert run(conn, CRON, at=NOW + timedelta(hours=4, minutes=10))["kept"] == 2
    assert steam.paths() == []
    assert run(conn, CRON, at=NOW + timedelta(hours=4, minutes=40))["drew"] == 2
    assert drawn(conn, note)["meter"]["value"] == 4


async def test_a_key_steam_refuses_fails_the_cron_in_the_owners_words_without_the_key(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    from tests.test_steam_ppl6 import FORBIDDEN, Refused

    await place(client, WALK)
    steam.fail[OWNED] = Refused(403, FORBIDDEN)
    with pytest.raises(Exception, match="didn't accept the key") as failed:
        run(conn, CRON, at=NOW + timedelta(hours=4))
    assert KEY not in str(failed.value) and KEY not in everything(conn)


async def test_the_cron_with_no_card_placed_asks_steam_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    assert run(conn, CRON) is None and steam.paths() == []


async def test_a_card_taken_out_of_the_note_is_not_drawn_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    note = await place(client, WALK)
    gone = await client.patch(f"{OBJECTS}/{note}", json={"blocks": {"version": 1, "blocks": []}})
    assert gone.status_code == 200, gone.text
    steam.log.clear()
    assert run(conn, CRON, at=NOW + timedelta(hours=4)) is None and steam.paths() == []
    assert surfaces.list_surfaces(conn, slot=plugin_blocks.SLOT, target_object_id=note) == []


# --- the assistant's card ---


async def tool(client: httpx.AsyncClient, **asked: Any) -> dict[str, Any]:
    ran = await client.post(f"/api/v1/plugins/{ID}/run",
                            json={"trigger": "tool:game_card", "input": asked})  # fmt: skip
    assert ran.status_code == 200, ran.text
    return dict(ran.json()["result"])


async def test_a_capture_that_says_a_game_was_finished_answers_its_card_and_records_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    answer = await tool(client, title="Big Walk")
    assert answer == {
        "done": "Put the Steam card of Big Walk in the note",
        "added": True,
        "card": {"view": VIEW, "label": "Big Walk", "params": {"appid": WALK}},
    }
    assert steam.paths() == [OWNED]  # the library, nothing more: Steam has no write call
    assert [k for k in kept(conn, "library")[0]] == ["read_at", "games"]


async def test_the_core_places_that_card_in_the_note_and_the_plugin_draws_it(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    answer = await tool(client, title="big walk")  # as the owner wrote it, in lower case
    made = await client.post(OBJECTS, json={"kind": "note", "title": "Terminé Big Walk con Ana"})
    note = str(made.json()["id"])
    with conn:
        lines, saved = tool_cards.place(
            conn,
            note,
            [
                {"plugin_id": ID, "text": answer["done"], "ok": True, "card": answer["card"]}
            ],  # fmt: skip
        )
    assert saved is not None and "card" in lines[0]
    objects.after_update(conn, saved[0], saved[1], saved=True, embed=False)
    (block,) = [b for b in saved[0].blocks["blocks"] if b["type"] == "plugin_view"]  # type: ignore[index]
    assert (block["plugin"], block["view"], block["params"]) == (ID, VIEW, {"appid": WALK})
    assert drawn(conn, note, 0)["meter"]["max"] == 6


@pytest.mark.parametrize(
    "title",
    [
        "Big Walk",
        "BIG WALK",
        "  big walk ",
        "Big  Walk!",
        "Spyro Reignited Trilogy",
        "Spyro™ Reignited Trilogy",
    ],
)
async def test_a_title_is_matched_as_it_is_or_without_case_accents_and_marks(
    client: httpx.AsyncClient, steam: Library, title: str
) -> None:
    answer = await tool(client, title=title)
    assert answer["added"] is True and answer["card"]["params"]["appid"] in (WALK, SPYRO)


async def test_a_title_no_game_is_called_is_never_guessed_and_names_the_closest_few(
    client: httpx.AsyncClient, steam: Library
) -> None:
    answer = await tool(client, title="Big Wak")
    assert answer["added"] is False and "card" not in answer
    assert answer["done"] == (
        "Nothing in your Steam library is called Big Wak: the closest are Big Walk, Big Ambitions"
    )
    assert answer["candidates"] == [{"title": "Big Walk", "appid": WALK},
                                    {"title": "Big Ambitions", "appid": BIG_AMBITIONS}]  # fmt: skip
    assert answer["not_done"] == ["title"]
    nothing = await tool(client, title="Zzzzzz Qqqq")
    assert nothing["candidates"] == [] and "nothing is close" in nothing["done"]
    assert nothing["added"] is False and "card" not in nothing


async def test_a_second_call_with_the_candidates_appid_puts_the_card_and_a_missing_one_does_not(
    client: httpx.AsyncClient, steam: Library
) -> None:
    again = await tool(client, title="Big Wak", appid=WALK)
    assert again["added"] is True and again["card"]["params"] == {"appid": WALK}
    unowned = await tool(client, title="Big Wak", appid=999)
    assert unowned["added"] is False and "card" not in unowned


async def test_two_games_with_the_same_name_are_not_chosen_between(
    client: httpx.AsyncClient, steam: Library
) -> None:
    steam.owned = [
        {"appid": 1, "name": "Doom", "playtime_forever": 6, "rtime_last_played": ago(days=2)},
        {"appid": 2, "name": "Doom", "playtime_forever": 60},
    ]  # fmt: skip
    answer = await tool(client, title="doom")
    assert answer["added"] is False and "several games are called that" in answer["done"]
    assert [c["appid"] for c in answer["candidates"]] == [1, 2]


async def test_the_tool_says_in_words_when_the_library_is_private_or_the_key_is_refused(
    client: httpx.AsyncClient, conn: sqlite3.Connection, steam: Library
) -> None:
    from tests.test_steam_ppl6 import FORBIDDEN, Refused

    asked = {"trigger": "tool:game_card", "input": {"title": "Big Walk"}}
    steam.owned = None
    private = await client.post(f"/api/v1/plugins/{ID}/run", json=asked)
    assert private.json()["run"]["status"] == "error" and private.json()["result"] is None
    assert "game details aren't public" in private.json()["health"]["message"]
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    (tool_trigger,) = [t for t in manifest["triggers"] if t.get("name") == "game_card"]
    steam.fail[OWNED] = Refused(403, FORBIDDEN)
    with pytest.raises(Exception, match="didn't accept the key") as failed:
        run(conn, tool_trigger, {"title": "Big Walk"}, NOW + timedelta(hours=1))
    assert KEY not in str(failed.value) and KEY not in everything(conn)
