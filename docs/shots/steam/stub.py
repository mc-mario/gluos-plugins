"""A stand-in for api.steampowered.com, for the visual check of PPL.6 only (invented data).

    python3 stub.py <port> <scenario>      scenarios: playing, offline, private, key, notes

``notes`` (PPL.7) is the library behind a game's card in a note: Big Walk with 23 of its 41
achievements unlocked, Roboquest, which has no achievements, and a few more games to find from
the ``@`` menu.

It answers the paths the steam plugin asks, with times relative to when it started. Every picture
it names is a real square game icon on Steam's image servers (about 38 px, as the API gives them
in ``img_icon_url``). Real avatars and achievement icons are square too but come only with a
real key and are real people's, so the avatars and achievement icons here are other games' icons,
one distinct picture each, square like the real ones.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

port, scenario = int(sys.argv[1]), sys.argv[2]
now = int(time.time())
H, D = 3600, 86400
ME, ANA, KURO, LIA = "76561198000000001", "76561198000000002", "76561198000000003", "76561198000000004"
POE, WALK, SPYRO, ROBO, DRG = 2694490, 1983420, 996580, 692890, 548430
APPS = "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{}/{}.jpg"
ICON = {  # appid -> img_icon_url, hashes of real games' icons
    POE: "fa8ff2005f65d0cbc7403a5b18ca77c0bbc9d05a",
    WALK: "c3936c7bd062265bc473f2fbe9db5894db32bf3c",
    SPYRO: "58d9d5bb243382cdb00259733d71e7621f502a2d",
    ROBO: "3312e8dd4028e24c438abefeea65c28f21aeeaf9",
    DRG: "e033e23c29a192a17c16a7645a2b423ac64ff447",
}
ICON_NOTES = {  # the same, for the notes scenario's own games (community_icon of Steam's public store data)
    1478500: "aba91d96c91f87c1aa3d87eedae20fbbf01f2d54",  # Big Walk
    1331550: "60aebf00570326de512e63db245f1da5a82e30b8",  # Big Ambitions
}
ICON.update(ICON_NOTES)


BIGAMB = 1331550
BW = 1478500  # Big Walk, the real appid: its header is a real picture on Steam's image servers
AMB_ICON = None  # a game Steam names no icon for


def pic(appid):
    return APPS.format(appid, ICON[appid])


# the avatars: a game's square icon each (steam's default avatar is a grey "?", so not that)
AVATARS = {ME: pic(DRG), ANA: pic(ROBO), KURO: pic(SPYRO), LIA: pic(POE)}

GAMES = [  # appid, name, minutes in two weeks, total minutes, last played
    (POE, "Path of Exile 2", 648, 7000, now - 1 * D),
    (WALK, "Big Walk", 570, 570, now - 3 * D),
    (SPYRO, "Spyro Reignited Trilogy", 408, 900, now - 5 * D),
    (ROBO, "Roboquest", 96, 300, now - 9 * D),
    (DRG, "Deep Rock Galactic", 78, 4000, now - 11 * D),
]
MINE = {
    POE: [("ACT3", "Act III Complete", now - 1 * D, 12.0)],
    WALK: [("SUMMIT", "To the Summit", now - 2 * H, 4.1), ("FOG", "Together in the Fog", now - 2 * H, 31.0)],
    SPYRO: [("SUNNY", "Sunny Villa 100%", now - 5 * D, 7.5)],
    ROBO: [("R1", "First Run", now - 9 * D, 60.0)],
    DRG: [],
}
THEIRS = {
    (ANA, WALK): [("FOG", "Together in the Fog", now - 3 * H, 31.0)],
    (KURO, DRG): [("KARL", "Karl Approves", now - 1 * H, 9.0)],
}
FRIENDS = {
    ANA: {"steamid": ANA, "personaname": "Ana", "personastate": 1, "communityvisibilitystate": 3,
          "gameid": str(WALK), "gameextrainfo": "Big Walk", "avatarfull": AVATARS[ANA]},
    KURO: {"steamid": KURO, "personaname": "kuro", "personastate": 0, "communityvisibilitystate": 3,
           "lastlogoff": now - 1 * H, "avatarfull": AVATARS[KURO]},
    LIA: {"steamid": LIA, "personaname": "Lia", "personastate": 0, "communityvisibilitystate": 3,
          "lastlogoff": now - 20 * D, "avatarfull": AVATARS[LIA]},
}  # fmt: skip
THEIR_GAMES = {ANA: [(WALK, "Big Walk", 120)], KURO: [(DRG, "Deep Rock Galactic", 300)], LIA: []}


LIBRARY = [  # what the notes scenario's @ menu offers: the one played last first
    {"appid": BW, "name": "Big Walk", "playtime_forever": 570, "rtime_last_played": now - 3 * D, "img_icon_url": ICON[BW]},
    {"appid": POE, "name": "Path of Exile 2", "playtime_forever": 7000, "rtime_last_played": now - 1 * D, "img_icon_url": ICON[POE]},
    {"appid": ROBO, "name": "Roboquest", "playtime_forever": 300, "rtime_last_played": now - 9 * D, "img_icon_url": ICON[ROBO]},
    {"appid": SPYRO, "name": "Spyro Reignited Trilogy", "playtime_forever": 900, "rtime_last_played": now - 40 * D, "img_icon_url": ICON[SPYRO]},
    {"appid": DRG, "name": "Deep Rock Galactic", "playtime_forever": 4000, "rtime_last_played": now - 11 * D, "img_icon_url": ICON[DRG]},
    {"appid": BIGAMB, "name": "Big Ambitions", "playtime_forever": 24, "img_icon_url": ICON[BIGAMB]},
]
# Big Walk's 41 achievements: the first 23 unlocked. Share of players, rarest first among the unlocked.
WALK_NAMES = ["To the Summit", "No Compass", "Together in the Fog", "Steady Steps", "Last One Up", "Camp Fire",
              "Dawn Patrol", "Cairn Builder", "Long Way Round", "First Light"]
WALK_SHARES = [4.1, 7.3, 11.2, 18.0, 22.4, 27.0, 33.5, 41.0, 48.0, 55.0]
WALK_ALL = [(f"W{i}", WALK_NAMES[i] if i < 10 else f"Trail {i - 9}", i < 23, WALK_SHARES[i] if i < 10 else 60.0 + i / 2)
            for i in range(41)]


def me():
    out = {"steamid": ME, "personaname": "Endirable", "avatarfull": AVATARS[ME], "communityvisibilitystate": 3,
           "personastate": 1}  # fmt: skip
    if scenario == "private":
        out["communityvisibilitystate"] = 1
    elif scenario == "offline":
        out.update(personastate=0, lastlogoff=now - 3 * H)
    else:
        out.update(gameid=str(POE), gameextrainfo="Path of Exile 2")
    return out


ACHIEVEMENT_ICON = {  # one distinct square picture per achievement
    "ACT3": pic(DRG), "SUMMIT": pic(SPYRO), "FOG": pic(ROBO), "SUNNY": pic(POE),
    "R1": pic(WALK), "KARL": pic(WALK),
}


def achievements(steamid, appid):
    if scenario == "notes" and steamid == ME:
        if appid != BW:
            return None  # no stats: Steam answers 400
        items = [{"apiname": a, "achieved": int(got), "unlocktime": now - 2 * D if got else 0, "name": n}
                 for a, n, got, _ in WALK_ALL]
        return {"playerstats": {"steamID": steamid, "gameName": "x", "achievements": items, "success": True}}
    rows = MINE.get(appid, []) if steamid == ME else THEIRS.get((steamid, appid), [])
    items = [{"apiname": a, "achieved": 1, "unlocktime": t, "name": n} for a, n, t, _ in rows]
    return {"playerstats": {"steamID": steamid, "gameName": "x", "achievements": items, "success": True}}


class Steam(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, code, body, kind="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path.strip("/")
        if scenario == "key" and "key" in q:
            return self.send(403, b"<html><body><h1>Forbidden</h1></body></html>", "text/html")
        if path == "ISteamUser/GetPlayerSummaries/v2":
            ids = q["steamids"].split(",")
            return self.send(200, {"response": {"players": [me() if i == ME else FRIENDS[i] for i in ids if i == ME or i in FRIENDS]}})
        if path == "ISteamUser/GetFriendList/v1":
            if scenario == "private":
                return self.send(401, b"Unauthorized", "text/plain")
            return self.send(200, {"friendslist": {"friends": [{"steamid": i, "relationship": "friend"} for i in FRIENDS]}})
        if path == "IPlayerService/GetRecentlyPlayedGames/v1":
            if q["steamid"] == ME:
                if scenario == "private":
                    return self.send(200, {"response": {}})
                games = [{"appid": a, "name": n, "playtime_2weeks": m, "playtime_forever": t, "img_icon_url": ICON[a]} for a, n, m, t, _ in GAMES]
                return self.send(200, {"response": {"total_count": len(games), "games": games}})
            games = [{"appid": a, "name": n, "playtime_2weeks": m} for a, n, m in THEIR_GAMES[q["steamid"]]]
            return self.send(200, {"response": {"total_count": len(games), "games": games}})
        if path == "IPlayerService/GetOwnedGames/v1":
            if scenario == "notes":
                return self.send(200, {"response": {"game_count": len(LIBRARY), "games": LIBRARY}})
            return self.send(200, {"response": {"games": [{"appid": a, "rtime_last_played": t, "img_icon_url": ICON[a]} for a, _, _, _, t in GAMES]}})
        if path == "ISteamUserStats/GetPlayerAchievements/v1":
            if scenario == "private" and q["steamid"] == ME:
                return self.send(403, {"playerstats": {"error": "Profile is not public", "success": False}})
            found = achievements(q["steamid"], int(q["appid"]))
            if found is None:
                return self.send(400, {"playerstats": {"error": "Requested app has no stats", "success": False}})
            return self.send(200, found)
        if path == "ISteamUserStats/GetSchemaForGame/v2":
            app = int(q["appid"])
            if scenario == "notes":
                names = [pic(g) for g in (DRG, SPYRO, ROBO, POE, WALK)]
                icons = [{"name": a, "displayName": n, "icon": names[i % 5]} for i, (a, n, _, _) in enumerate(WALK_ALL)]
                return self.send(200, {"game": {"gameName": "x", "availableGameStats": {"achievements": icons if app == BW else []}}})
            rows = [r for r in [*MINE.get(app, []), *[x for (f, a), v in THEIRS.items() if a == app for x in v]]]
            icons = [{"name": a, "displayName": n, "icon": ACHIEVEMENT_ICON[a]} for a, n, _, _ in rows]
            return self.send(200, {"game": {"gameName": "x", "availableGameStats": {"achievements": icons}}})
        if path == "ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2":
            app = int(q["gameid"])
            if scenario == "notes":
                everyone = [{"name": a, "percent": str(p)} for a, _, _, p in WALK_ALL] if app == BW else []
                return self.send(200, {"achievementpercentages": {"achievements": everyone}})
            rows = [*MINE.get(app, []), *[x for (f, a), v in THEIRS.items() if a == app for x in v]]
            return self.send(200, {"achievementpercentages": {"achievements": [{"name": a, "percent": str(p)} for a, _, _, p in rows]}})
        return self.send(404, {})


HTTPServer(("127.0.0.1", port), Steam).serve_forever()
