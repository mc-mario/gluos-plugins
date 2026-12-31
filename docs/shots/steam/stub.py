"""A stand-in for api.steampowered.com, for the visual check of PPL.6 only (invented data).

    python3 stub.py <port> <scenario>      scenarios: playing, offline, private, key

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
            return self.send(200, {"response": {"games": [{"appid": a, "rtime_last_played": t, "img_icon_url": ICON[a]} for a, _, _, _, t in GAMES]}})
        if path == "ISteamUserStats/GetPlayerAchievements/v1":
            if scenario == "private" and q["steamid"] == ME:
                return self.send(403, {"playerstats": {"error": "Profile is not public", "success": False}})
            return self.send(200, achievements(q["steamid"], int(q["appid"])))
        if path == "ISteamUserStats/GetSchemaForGame/v2":
            app = int(q["appid"])
            rows = [r for r in [*MINE.get(app, []), *[x for (f, a), v in THEIRS.items() if a == app for x in v]]]
            icons = [{"name": a, "displayName": n, "icon": ACHIEVEMENT_ICON[a]} for a, n, _, _ in rows]
            return self.send(200, {"game": {"gameName": "x", "availableGameStats": {"achievements": icons}}})
        if path == "ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2":
            app = int(q["gameid"])
            rows = [*MINE.get(app, []), *[x for (f, a), v in THEIRS.items() if a == app for x in v]]
            return self.send(200, {"achievementpercentages": {"achievements": [{"name": a, "percent": str(p)} for a, _, _, p in rows]}})
        return self.send(404, {})


HTTPServer(("127.0.0.1", port), Steam).serve_forever()
