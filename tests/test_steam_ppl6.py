"""PPL.6: the steam plugin, on its real manifest and handler, a real database and Huey.

The only fake is the outbound HTTP call (``urllib.request.urlopen``): a small Steam world that
answers the official Web API's paths, records each request and can fail on demand. No test
touches the network, and none has a real key.
"""

import email.message
import io
import json
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import JsonValue

from glueos import agentic, validation
from glueos.plugins import registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "steam"
KEY = "0123456789abcdef" * 2
ME = "76561198000000001"
CONFIG: dict[str, JsonValue] = {"api_key": KEY, "profile": ME}
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
PRESENCE: dict[str, JsonValue] = {"type": "cron", "expr": "*/5 * * * *"}
GAMES: dict[str, JsonValue] = {"type": "cron", "expr": "7,37 * * * *"}
FRIENDS: dict[str, JsonValue] = {"type": "cron", "expr": "3,18,33,48 * * * *"}
REFRESH: dict[str, JsonValue] = {"type": "action", "id": "refresh"}
PROFILE, RECENT, ACTIVITY = (f"plugin:{ID}:{n}" for n in ("profile", "recent", "activity"))
POE, WALK, SPYRO, DRG = 2694490, 1900050, 996580, 548430
ICONS = {
    POE: "fa8ff2005f65d0cbc7403a5b18ca77c0bbc9d05a",
    SPYRO: "58d9d5bb243382cdb00259733d71e7621f502a2d",
}
APPS = "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps"
SUMMARIES = "ISteamUser/GetPlayerSummaries/v2"
VANITY = "ISteamUser/ResolveVanityURL/v1"
FRIEND_LIST = "ISteamUser/GetFriendList/v1"
RECENTLY = "IPlayerService/GetRecentlyPlayedGames/v1"
OWNED = "IPlayerService/GetOwnedGames/v1"
ACHIEVEMENTS = "ISteamUserStats/GetPlayerAchievements/v1"
SCHEMA = "ISteamUserStats/GetSchemaForGame/v2"
SHARES = "ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2"
FORBIDDEN = b"<html><head><title>Forbidden</title></head><body><h1>Forbidden</h1></body></html>"
NOT_PUBLIC = json.dumps({"playerstats": {"error": "Profile is not public", "success": False}})


def stamp(**ago: float) -> int:
    return int((NOW - timedelta(**ago)).timestamp())


def at(**later: float) -> datetime:
    return NOW + timedelta(**later)


class Refused(urllib.error.HTTPError):
    """What urlopen raises for an HTTP status: with a body to read, as the real one has."""

    def __init__(self, code: int, body: bytes | str = b"") -> None:
        raw = body.encode() if isinstance(body, str) else body
        super().__init__(
            "https://api.steampowered.com/x", code, "x", email.message.Message(), io.BytesIO(raw)
        )


class Response(io.BytesIO):
    status = 200


class World:
    """Steam as far as the plugin asks of it. Edit it between runs; ``log`` is every request."""

    def __init__(self) -> None:
        self.log: list[tuple[str, dict[str, str]]] = []
        self.fail: dict[str, BaseException] = {}  # a path -> what urlopen raises for it
        self.me: dict[str, Any] = {
            "steamid": ME, "personaname": "Endirable", "communityvisibilitystate": 3,
            "personastate": 1, "lastlogoff": stamp(hours=3),
            "avatarfull": "https://avatars.steamstatic.com/aaa_full.jpg",
        }  # fmt: skip
        self.vanity: dict[str, str] = {"endirable": ME}
        self.recent: dict[str, Any] | None = {
            "total_count": 3,
            "games": [
                {"appid": POE, "name": "Path of Exile 2", "playtime_2weeks": 648,
                 "playtime_forever": 7000, "img_icon_url": ICONS[POE]},
                {"appid": WALK, "name": "Big Walk", "playtime_2weeks": 570,
                 "playtime_forever": 570},
                {"appid": SPYRO, "name": "Spyro Reignited Trilogy", "playtime_2weeks": 408,
                 "playtime_forever": 900, "img_icon_url": "not-a-hash"},
            ],
        }  # fmt: skip
        self.last_played = {POE: stamp(days=1), WALK: stamp(days=3), SPYRO: stamp(days=5)}
        # (steamid, appid) -> [(apiname, display name, unlocktime)]; none here: no stats
        self.unlocked: dict[tuple[str, int], list[tuple[str, str, int]]] = {
            (ME, POE): [("ACT3", "Act III Complete", stamp(days=1))],
            (ME, WALK): [
                ("SUMMIT", "To the Summit", stamp(hours=2)),
                ("FOG", "Together in the Fog", stamp(hours=2)),
            ],
            (ME, SPYRO): [("SUNNY", "Sunny Villa 100%", stamp(days=5))],
        }  # fmt: skip
        self.shares = {"SUMMIT": "4.1", "FOG": 31.0, "ACT3": "12.0", "SUNNY": "7.5"}
        self.friends: list[str] = []
        self.people: dict[str, dict[str, Any]] = {}
        self.theirs: dict[str, list[dict[str, Any]]] = {}  # a friend's recently played games

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        url = urlsplit(request.full_url)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path.strip("/")
        assert (url.scheme, url.netloc, request.get_method()) == (
            "https",
            "api.steampowered.com",
            "GET",
        )
        assert timeout is not None and 0 < timeout <= 10
        self.log.append((path, query))
        if path in self.fail:
            raise self.fail[path]
        answer = getattr(self, "on_" + path.replace("/", "_"))(query)
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return Response(body)

    def paths(self) -> list[str]:
        return [p for p, _ in self.log]

    def on_ISteamUser_GetPlayerSummaries_v2(self, q: dict[str, str]) -> Any:
        found = [
            self.me if i == ME else self.people[i]
            for i in q["steamids"].split(",")
            if i == ME or i in self.people
        ]
        return {"response": {"players": found}}

    def on_ISteamUser_ResolveVanityURL_v1(self, q: dict[str, str]) -> Any:
        if q["vanityurl"] in self.vanity:
            return {"response": {"steamid": self.vanity[q["vanityurl"]], "success": 1}}
        return {"response": {"success": 42, "message": "No match"}}

    def on_ISteamUser_GetFriendList_v1(self, q: dict[str, str]) -> Any:
        return {
            "friendslist": {
                "friends": [{"steamid": i, "relationship": "friend"} for i in self.friends]
            }
        }

    def on_IPlayerService_GetRecentlyPlayedGames_v1(self, q: dict[str, str]) -> Any:
        if q["steamid"] == ME:
            return {"response": self.recent if self.recent is not None else {}}
        games = self.theirs.get(q["steamid"])
        return {
            "response": {"total_count": len(games), "games": games} if games is not None else {}
        }

    def on_IPlayerService_GetOwnedGames_v1(self, q: dict[str, str]) -> Any:
        assert q["include_appinfo"] == "1" and q["include_played_free_games"] == "1"
        games = [
            {
                "appid": a,
                "rtime_last_played": t,
                **({"img_icon_url": ICONS[a]} if a in ICONS else {}),
            }
            for a, t in self.last_played.items()
        ]
        return {"response": {"game_count": len(games), "games": games}}

    def on_ISteamUserStats_GetPlayerAchievements_v1(self, q: dict[str, str]) -> Any:
        rows = self.unlocked.get((q["steamid"], int(q["appid"])))
        if rows is None:
            raise Refused(
                400,
                json.dumps(
                    {"playerstats": {"error": "Requested app has no stats", "success": False}}
                ),
            )
        achievements = [
            {"apiname": a, "achieved": 1, "unlocktime": t, "name": n, "description": "d"}
            for a, n, t in rows
        ]
        return {
            "playerstats": {
                "steamID": q["steamid"],
                "gameName": "g",
                "achievements": achievements,
                "success": True,
            }
        }

    def on_ISteamUserStats_GetSchemaForGame_v2(self, q: dict[str, str]) -> Any:
        names = {
            a
            for (_, app), rows in self.unlocked.items()
            if app == int(q["appid"])
            for a, _, _ in rows
        }
        icons = [
            {"name": a, "displayName": a, "icon": f"https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{q['appid']}/{a.lower()}.jpg"}
            for a in sorted(names)
        ]  # fmt: skip
        return {"game": {"gameName": "g", "availableGameStats": {"achievements": icons}}}

    def on_ISteamUserStats_GetGlobalAchievementPercentagesForApp_v2(self, q: dict[str, str]) -> Any:
        assert "key" not in q  # Steam wants none here
        return {
            "achievementpercentages": {
                "achievements": [{"name": a, "percent": p} for a, p in self.shares.items()]
            }
        }


@pytest.fixture
def steam(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()
    monkeypatch.setattr(urllib.request, "urlopen", world)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return world


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("steam must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    registry.install(conn, json.loads((PLUGINS / ID / "plugin.json").read_text()))
    registry.enable(conn, ID, CONFIG)
    return conn


def run(conn: sqlite3.Connection, trigger: dict[str, JsonValue], when: datetime = NOW) -> JsonValue:
    result, published = runtime.run_plugin(
        conn, ID, trigger, {}, plugins_dir=PLUGINS, policy=Policy(), at=when
    )
    runtime.announce(published)
    return result


def surface(conn: sqlite3.Connection, surface_id: str) -> list[dict[str, Any]] | None:
    row = conn.execute(
        "SELECT json(a2ui_components) AS c FROM surfaces WHERE surface_id = ?", (surface_id,)
    ).fetchone()
    if row is None:
        return None
    components = json.loads(row["c"])
    assert validation.validate_surface({"slot": "glance", "components": components}) == []
    return components


def by_id(components: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    assert components is not None
    return {c["id"]: c for c in components}


def rows(conn: sqlite3.Connection, surface_id: str, list_id: str) -> list[dict[str, Any]]:
    return by_id(surface(conn, surface_id))[list_id]["items"]


def titles(conn: sqlite3.Connection, surface_id: str, list_id: str) -> list[str]:
    return [r["title"] for r in rows(conn, surface_id, list_id)]


def words(components: list[dict[str, Any]] | None) -> str:
    """Every word a block says, with the ones of its rows, as one text."""
    assert components is not None
    said = []
    for c in components:
        for field in ("text", "detail", "title", "caption"):
            if isinstance(c.get(field), str):
                said.append(c[field])
        for row in c.get("items", []):
            said += [row["title"], row.get("caption", ""), *row.get("figures", [])]
    return " | ".join(said)


def everything(conn: sqlite3.Connection) -> str:
    """All that the plugin kept or showed, as text: nowhere in it may the key be."""
    kept = [
        dict(r) for r in conn.execute("SELECT * FROM plugin_records WHERE plugin_id = ?", (ID,))
    ]
    shown = [
        dict(r)
        for r in conn.execute("SELECT * FROM surfaces WHERE producer = ?", (f"plugin:{ID}",))
    ]
    made = [dict(r) for r in conn.execute("SELECT * FROM runs")]
    return json.dumps([kept, shown, made], default=str)


# --- what the plugin is ---


def test_it_declares_three_home_blocks_and_asks_for_no_more_than_it_uses() -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert [b["surface_id"] for b in manifest["home_blocks"]] == [PROFILE, RECENT, ACTIVITY]
    assert [b["title"] for b in manifest["home_blocks"]] == [
        "Steam",
        "Recently played",
        "Steam activity",
    ]
    assert sorted(manifest["capabilities"]) == [
        "records:read",
        "records:write",
        "surfaces:glance",
        "surfaces:object.block",  # the game card of PPL.7 (tests/test_steam_game_ppl7.py)
    ]
    assert manifest["config_schema"]["properties"]["api_key"]["writeOnly"] is True
    assert manifest["mode"] == "deterministic"
    assert "api.steampowered.com" in manifest["description"]


# --- the Steam block ---


def test_the_steam_block_says_what_you_play_since_when_a_run_first_saw_it(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.me.update(gameid=str(POE), gameextrainfo="Path of Exile 2")
    run(installed, PRESENCE, NOW)
    parts = by_id(surface(installed, PROFILE))
    assert parts["title"]["text"] == "Steam" and parts["status"]["text"] == "Playing"
    (row,) = parts["who"]["items"]
    assert row == {
        "title": "Endirable",
        "caption": "Playing Path of Exile 2 since 12:00",
        "image": {
            "url": "https://avatars.steamstatic.com/aaa_full.jpg",
            "description": "Endirable's avatar",
        },
    }
    run(installed, PRESENCE, at(minutes=5))  # the same game still running: the start stays
    assert rows(installed, PROFILE, "who")[0]["caption"] == "Playing Path of Exile 2 since 12:00"
    steam.me.update(gameid=str(SPYRO), gameextrainfo="Spyro Reignited Trilogy")
    run(installed, PRESENCE, at(minutes=10))  # another game: its own start
    assert (
        rows(installed, PROFILE, "who")[0]["caption"]
        == "Playing Spyro Reignited Trilogy since 12:10"
    )


def test_it_is_online_or_offline_with_the_last_time_steam_gives(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, PRESENCE)
    assert words(surface(installed, PROFILE)) == "Steam | Online | Endirable | Online"
    steam.me.update(personastate=0, lastlogoff=stamp(days=1, hours=-1))  # yesterday 13:00
    run(installed, PRESENCE, at(minutes=5))
    assert rows(installed, PROFILE, "who")[0]["caption"] == "Last seen yesterday 13:00"
    assert by_id(surface(installed, PROFILE))["status"]["text"] == "23 h ago"
    del steam.me["lastlogoff"]  # Steam does not always say
    run(installed, PRESENCE, at(minutes=10))
    assert rows(installed, PROFILE, "who")[0]["caption"] == "Offline"


def test_a_run_with_nothing_on_is_one_call_and_a_custom_name_is_resolved_once(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, PRESENCE)
    assert steam.paths() == [SUMMARIES]
    registry.enable(installed, ID, {"api_key": KEY, "profile": "endirable"})
    steam.log.clear()
    run(installed, PRESENCE, at(minutes=5))
    run(installed, PRESENCE, at(minutes=10))
    assert steam.paths() == [VANITY, SUMMARIES, SUMMARIES]  # asked once, then kept
    assert steam.log[0][1]["vanityurl"] == "endirable"


def test_a_name_steam_does_not_know_says_so_on_the_block(
    installed: sqlite3.Connection, steam: World
) -> None:
    registry.enable(installed, ID, {"api_key": KEY, "profile": "nobody-here"})
    with pytest.raises(Exception, match="doesn't know that profile name"):
        run(installed, PRESENCE)
    assert "Steam doesn't know that profile name" in words(surface(installed, PROFILE))


# --- Recently played ---


def test_recently_played_is_a_row_per_game_with_cover_hours_and_the_day_last_played(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, GAMES)
    parts = by_id(surface(installed, RECENT))
    assert (parts["title"]["text"], parts["status"]["text"]) == (
        "Recently played",
        "Last two weeks",
    )

    def row(name: str, url: str, hours: str, day: str) -> dict[str, Any]:
        return {"title": name, "figures": [f"{hours} h in two weeks", day],
                "image": {"url": url, "description": name}}  # fmt: skip

    wide = "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/header.jpg"
    # a square icon where Steam names one (the library list does when the recent list is
    # not a hash), the wide header only for a game with none
    spyro_icon = f"{APPS}/{SPYRO}/{ICONS[SPYRO]}.jpg"
    assert parts["games"]["items"] == [
        row("Path of Exile 2", f"{APPS}/{POE}/{ICONS[POE]}.jpg", "10.8", "Yesterday"),
        row("Big Walk", wide.format(WALK), "9.5", "28 Dec"),
        row("Spyro Reignited Trilogy", spyro_icon, "6.8", "26 Dec"),
    ]


def test_a_game_played_since_the_last_read_is_today_without_asking_for_the_library_again(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, GAMES)
    steam.log.clear()
    assert steam.recent
    steam.recent["games"][2]["playtime_forever"] += 30  # Spyro grew by half an hour
    run(installed, GAMES, at(minutes=30))
    assert OWNED not in steam.paths()  # the library is read every few hours, not every round
    spyro = [r for r in rows(installed, RECENT, "games") if r["title"].startswith("Spyro")][0]
    assert spyro["figures"][1] == "Today"
    assert titles(installed, RECENT, "games")[0] == "Spyro Reignited Trilogy"  # newest first


# --- achievements: found by comparing, never a burst ---


def test_the_first_run_keeps_old_achievements_as_known_and_lists_none_of_them(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.unlocked = {
        (ME, POE): [(f"OLD{n}", f"Old {n}", stamp(days=90 + n)) for n in range(40)],
        (ME, WALK): [(f"OLDER{n}", f"Older {n}", stamp(days=200 + n)) for n in range(25)],
    }
    run(installed, GAMES)
    assert surface(installed, ACTIVITY) is None  # nothing to say: no card that says so
    steam.log.clear()
    run(installed, GAMES, at(hours=3))
    assert surface(installed, ACTIVITY) is None
    steam.unlocked[(ME, POE)].append(("NEW", "Brand New", stamp(minutes=10)))
    run(installed, GAMES, at(hours=6))
    assert titles(installed, ACTIVITY, "you_list") == ["Brand New"]  # only what is new since


def test_the_first_run_lists_the_last_two_weeks_and_nothing_older_newest_first(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.unlocked[(ME, SPYRO)].append(("ANCIENT", "From Last Year", stamp(days=400)))
    run(installed, GAMES)
    assert titles(installed, ACTIVITY, "you_list") == [
        "To the Summit",
        "Together in the Fog",
        "Act III Complete",
        "Sunny Villa 100%",
    ]


def test_a_new_achievement_comes_first_with_its_icon_game_age_and_share(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, GAMES)
    steam.unlocked[(ME, POE)].append(("BOSS", "Dread Slayer", stamp(minutes=40)))
    steam.shares["BOSS"] = "2.34"
    run(installed, GAMES, at(minutes=30))  # inside the two hours between rounds: not asked yet
    assert titles(installed, ACTIVITY, "you_list")[0] == "To the Summit"
    run(installed, GAMES, at(hours=2, minutes=7))
    first = rows(installed, ACTIVITY, "you_list")[0]
    assert first["title"] == "Dread Slayer"
    assert first["figures"] == ["Path of Exile 2", "2 h ago", "2.3 % have it"]
    assert first["image"]["url"].endswith(f"/apps/{POE}/boss.jpg")
    walk = [r for r in rows(installed, ACTIVITY, "you_list") if r["title"] == "To the Summit"][0]
    assert walk["figures"][2] == "4.1 % have it" and walk["figures"][0] == "Big Walk"


def test_the_game_on_now_is_watched_on_every_presence_round_and_once_more_when_it_ends(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, GAMES)
    steam.me.update(gameid=str(POE), gameextrainfo="Path of Exile 2")
    steam.unlocked[(ME, POE)].append(("BOSS", "Dread Slayer", stamp(minutes=1)))
    steam.log.clear()
    run(installed, PRESENCE, at(minutes=15))  # inside the 2 h gap, but it is on now: ten minutes
    assert steam.paths()[:2] == [SUMMARIES, ACHIEVEMENTS]
    assert titles(installed, ACTIVITY, "you_list")[0] == "Dread Slayer"
    steam.unlocked[(ME, POE)].append(("LAST", "Last Light", stamp(minutes=0)))
    for name in ("gameid", "gameextrainfo"):
        del steam.me[name]  # the game ended
    run(installed, PRESENCE, at(minutes=16))
    assert titles(installed, ACTIVITY, "you_list")[0] == "Last Light"  # asked once more, gap or not


def test_a_game_with_no_stats_is_not_asked_again_for_a_month(
    installed: sqlite3.Connection, steam: World
) -> None:
    del steam.unlocked[(ME, SPYRO)]
    run(installed, GAMES)
    asked = [q["appid"] for p, q in steam.log if p == ACHIEVEMENTS]
    assert str(SPYRO) in asked
    steam.log.clear()
    run(installed, GAMES, at(hours=3))
    assert str(SPYRO) not in [q["appid"] for p, q in steam.log if p == ACHIEVEMENTS]
    steam.log.clear()
    run(installed, GAMES, at(days=31))
    assert str(SPYRO) in [q["appid"] for p, q in steam.log if p == ACHIEVEMENTS]


# --- friends ---


def friends_world(steam: World) -> None:
    ana, kuro = "76561198000000002", "76561198000000003"
    steam.friends = [ana, kuro]
    steam.people = {
        ana: {"steamid": ana, "personaname": "Ana", "personastate": 1, "gameid": str(WALK),
              "gameextrainfo": "Big Walk", "avatarfull": "https://avatars.steamstatic.com/ana_full.jpg"},
        kuro: {"steamid": kuro, "personaname": "kuro", "personastate": 0,
               "lastlogoff": stamp(days=30)},
    }  # fmt: skip
    steam.theirs = {
        ana: [
            {"appid": WALK, "name": "Big Walk", "playtime_2weeks": 120},
            {"appid": 7, "name": "Other", "playtime_2weeks": 600},
        ]
    }
    steam.unlocked[(ana, WALK)] = [("SUMMIT", "To the Summit", stamp(days=10))]
    steam.unlocked[(ana, 7)] = [
        ("X", "Elsewhere", stamp(minutes=5))
    ]  # a game you did not play lately


def test_a_friend_playing_shows_on_the_friends_tab_and_one_not_online_does_not(
    installed: sqlite3.Connection, steam: World
) -> None:
    friends_world(steam)
    run(installed, GAMES)
    run(installed, FRIENDS)
    parts = by_id(surface(installed, ACTIVITY))
    assert [t["label"] for t in parts["tabs"]["tabs"]] == ["You", "Friends"]
    (ana,) = parts["friends_list"]["items"]
    assert ana == {
        "title": "Ana", "figures": ["Playing Big Walk"],
        "image": {"url": "https://avatars.steamstatic.com/ana_full.jpg",
                  "description": "Ana's avatar"},
    }  # fmt: skip
    asked = [q["steamids"] for p, q in steam.log if p == SUMMARIES and q["steamids"] != ME]
    assert asked == ["76561198000000002,76561198000000003"]  # all the friends in one call


def test_a_friends_achievement_counts_only_in_a_game_you_both_played_lately_and_never_in_a_burst(
    installed: sqlite3.Connection, steam: World
) -> None:
    friends_world(steam)
    run(installed, GAMES)
    run(installed, FRIENDS, at(minutes=1))
    assert "unlocked" not in words(surface(installed, ACTIVITY))  # the first look only records
    asked = [
        (q["steamid"], q["appid"]) for p, q in steam.log if p == ACHIEVEMENTS and q["steamid"] != ME
    ]
    assert asked == [("76561198000000002", str(WALK))]  # not "Other": you never played it lately
    steam.unlocked[("76561198000000002", WALK)].append(
        ("FOG", "Together in the Fog", stamp(minutes=-50))
    )
    run(installed, FRIENDS, at(minutes=18))  # inside the hour: no round of achievements yet
    assert "unlocked" not in words(surface(installed, ACTIVITY))
    run(installed, FRIENDS, at(hours=1, minutes=3))
    friend_rows = rows(installed, ACTIVITY, "friends_list")
    assert [r["title"] for r in friend_rows] == ["Ana", "Ana unlocked Together in the Fog"]
    assert friend_rows[1]["figures"] == ["Big Walk", "13 min ago", "31 % have it"]


def test_a_friend_with_private_details_is_left_alone_for_a_day(
    installed: sqlite3.Connection, steam: World
) -> None:
    friends_world(steam)
    del steam.theirs["76561198000000002"]  # Steam answers nothing for private game details
    run(installed, GAMES)
    run(installed, FRIENDS)
    steam.log.clear()
    run(installed, FRIENDS, at(hours=2))
    assert RECENTLY not in steam.paths() and ACHIEVEMENTS not in steam.paths()


def test_a_private_friend_list_says_so_on_the_friends_tab(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.fail[FRIEND_LIST] = Refused(401)
    run(installed, GAMES)
    run(installed, FRIENDS)
    parts = by_id(surface(installed, ACTIVITY))
    assert "friends list isn't public" in parts["friends_problem"]["text"]
    assert "friends_problem" in parts["friends_tab"]["children"] and "problem" not in "".join(
        parts["you_tab"]["children"]
    )


# --- a private profile, a bad key, Steam down ---


def test_a_private_profile_says_so_on_every_block_in_plain_words(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.me["communityvisibilitystate"] = 1
    steam.recent = None  # Steam answers nothing
    run(installed, PRESENCE)
    run(installed, GAMES)
    profile = by_id(surface(installed, PROFILE))
    assert profile["who"]["items"][0]["title"] == "Endirable"
    assert profile["problem"]["text"].startswith("Your Steam profile isn't public")
    assert profile["problem"]["tone"] == "failed"
    assert words(surface(installed, RECENT)).count("Your Steam profile isn't public") == 1
    assert "Your Steam profile isn't public" in words(surface(installed, ACTIVITY))
    assert ACHIEVEMENTS not in steam.paths()  # no point asking


def test_public_profile_with_private_game_details_says_that_instead(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.recent = None
    run(installed, PRESENCE)
    run(installed, GAMES)
    assert profile_clean(installed) and "Your game details aren't public" in words(
        surface(installed, RECENT)
    )


def profile_clean(conn: sqlite3.Connection) -> bool:
    return "problem" not in by_id(surface(conn, PROFILE))


def test_a_private_achievements_answer_is_game_details_too(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.fail[ACHIEVEMENTS] = Refused(403, NOT_PUBLIC)
    run(installed, GAMES)
    assert "Your game details aren't public" in words(surface(installed, RECENT))


def test_a_bad_key_says_so_on_every_block_and_fails_the_run_in_the_owners_words(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, GAMES)  # all well first: the blocks hold data
    for path in (SUMMARIES, RECENTLY):
        steam.fail[path] = Refused(403, FORBIDDEN)
    with pytest.raises(Exception, match="Steam didn't accept the key") as failed:
        run(installed, PRESENCE, at(minutes=5))
    assert getattr(type(failed.value), "for_owner", False) is True  # its words reach the page
    for block in (PROFILE, RECENT, ACTIVITY):
        assert "Steam didn't accept the key. Check it in this plugin's settings." in words(
            surface(installed, block)
        )
    assert KEY not in everything(installed)


def test_a_fixed_key_clears_its_words_from_every_block_on_the_next_run(
    installed: sqlite3.Connection, steam: World
) -> None:
    registry.enable(installed, ID, {"api_key": "hello", "profile": ME})
    with pytest.raises(Exception, match="didn't accept the key"):
        run(installed, PRESENCE)
    registry.enable(installed, ID, CONFIG)
    run(installed, PRESENCE, at(minutes=5))  # the games and the friends have not run yet
    for block in (PROFILE, RECENT, ACTIVITY):
        assert "accept the key" not in words(surface(installed, block) or [])


def test_a_key_that_is_not_a_steam_key_makes_no_call(
    installed: sqlite3.Connection, steam: World
) -> None:
    registry.enable(installed, ID, {"api_key": "hello", "profile": ME})
    with pytest.raises(Exception, match="Steam didn't accept the key"):
        run(installed, PRESENCE)
    assert steam.log == []
    assert "hello" not in everything(installed)


def test_steam_down_keeps_what_was_read_and_says_how_old_it_is(
    installed: sqlite3.Connection, steam: World
) -> None:
    run(installed, PRESENCE)
    run(installed, GAMES)
    for path in (SUMMARIES, RECENTLY):
        steam.fail[path] = Refused(503, "<html>Service Unavailable</html>")
    with pytest.raises(Exception, match="Steam isn't answering right now"):
        run(installed, PRESENCE, at(minutes=5))
    assert by_id(surface(installed, PROFILE))["who"]["items"][0]["title"] == "Endirable"
    badge = by_id(surface(installed, PROFILE))["problem"]
    assert badge["component"] == "SourceHealthBadge" and badge["status"] == "degraded"
    assert (
        badge["detail"] == "Steam isn't answering right now. It will try again soon."
        " Showing what it read 5 min ago."
    )
    steam.fail[RECENTLY] = urllib.error.URLError("unreachable")
    with pytest.raises(Exception, match="Steam isn't answering"):
        run(installed, GAMES, at(minutes=30))
    assert titles(installed, RECENT, "games")[0] == "Path of Exile 2"  # still the last good list


def test_when_steam_says_slow_down_nothing_is_asked_for_half_an_hour(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.fail[SUMMARIES] = Refused(429, "Too Many Requests")
    with pytest.raises(Exception, match="isn't answering"):
        run(installed, PRESENCE)
    steam.fail.clear()
    steam.log.clear()
    with pytest.raises(Exception, match="isn't answering"):
        run(installed, PRESENCE, at(minutes=5))
    assert steam.log == []  # it waited
    run(installed, PRESENCE, at(minutes=31))
    assert steam.paths() == [SUMMARIES]
    assert profile_clean(installed)


def test_the_key_goes_to_steam_in_the_query_and_nowhere_else(
    installed: sqlite3.Connection, steam: World
) -> None:
    friends_world(steam)
    steam.me.update(gameid=str(POE), gameextrainfo="Path of Exile 2")
    for trigger in (PRESENCE, GAMES, FRIENDS):
        run(installed, trigger)
    asked = {p: q.get("key") for p, q in steam.log}
    assert asked.pop(SHARES) is None
    assert set(asked.values()) == {KEY}
    assert KEY not in everything(installed)


def test_refresh_reads_everything_and_the_blocks_do_not_change_when_nothing_did(
    installed: sqlite3.Connection, steam: World
) -> None:
    friends_world(steam)
    run(installed, REFRESH)
    assert {PROFILE, RECENT, ACTIVITY} == {
        s for s in (PROFILE, RECENT, ACTIVITY) if surface(installed, s) is not None
    }
    updated = installed.execute(
        "SELECT surface_id, updated_at FROM surfaces WHERE producer = ?", (f"plugin:{ID}",)
    ).fetchall()
    run(installed, PRESENCE, at(minutes=5))
    again = installed.execute(
        "SELECT surface_id, updated_at FROM surfaces WHERE producer = ?", (f"plugin:{ID}",)
    ).fetchall()
    assert [tuple(r) for r in updated] == [
        tuple(r) for r in again
    ]  # not published again for nothing


def test_what_a_day_costs_stays_far_inside_valves_limit(
    installed: sqlite3.Connection, steam: World
) -> None:
    """A whole day of crons with a busy world: a handful of friends, a game always on."""
    friends_world(steam)
    steam.me.update(gameid=str(WALK), gameextrainfo="Big Walk")
    for minute in range(0, 24 * 60, 5):
        when = at(minutes=minute)
        run(installed, PRESENCE, when)
        if minute % 30 == 7 % 30 or minute % 30 == 0:
            run(installed, GAMES, when)
        if minute % 15 == 0:
            run(installed, FRIENDS, when)
    assert len(steam.log) < 1500  # against 100,000 a day
