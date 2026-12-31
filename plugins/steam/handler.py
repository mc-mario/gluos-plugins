"""Steam on the home: your profile, what you played lately and your achievements, from Valve's
official Steam Web API with the owner's own key. No page is read (no store, no community page), so
there are no reviews and no screenshots, and no model is called.

Three blocks, each added to Home by the owner on their own:

* ``plugin:steam:profile``: avatar, persona name and one line: *Playing <game> since <time>*,
  *Online*, or *Last seen <time>* when Steam gives it. Steam gives no start time, so "since" is
  when a run first saw that game running, kept while it stays the same.
* ``plugin:steam:recent``: the last two weeks, a row per game (cover, name, hours, day last played).
* ``plugin:steam:activity``: ``Tabs`` *You* (achievements unlocked, newest first) and *Friends*
  (friends playing now, and their achievements in games you both played lately).

Steam has no feed of activity, so an achievement is found by comparing ``GetPlayerAchievements``
with what an earlier run kept. A game seen for the first time is only recorded as known: its old
achievements never arrive as news (the "You" tab starts with those of the last two weeks, nothing
older).

How it is laid out, so a ``game`` view (PPL.7) can join it: the Steam client (``_fetch``) knows
the wire, ``Store`` keeps records, ``Run`` holds one run's state and flows (``presence``, ``games``,
``friends``) and the ``*_block`` functions draw. A flow that fails records *why* in ``status``; the
blocks say it in plain words, so a private profile or a bad key never shows as a stack or a code.

Calls stay far inside Steam's 100,000 a day per key: README.md counts them.
"""

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

API = "https://api.steampowered.com"
COVER = (
    "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/header.jpg"  # wide: for a card (PPL.7)
)
ICON = "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{}/{}.jpg"
USER_AGENT = "GlueOS-steam/0.1.0"
TIMEOUT_SECONDS = 8
MAX_BODY = 12 * 1024 * 1024  # a big library's GetOwnedGames is about 1 MB
PICTURE_HOSTS = ("steamstatic.com", "akamaihd.net", "steamcommunity.com", "steampowered.com")

PROFILE, RECENT, ACTIVITY = ("plugin:steam:profile", "plugin:steam:recent", "plugin:steam:activity")
CRON_PRESENCE, CRON_GAMES, CRON_FRIENDS = ("*/5 * * * *", "7,37 * * * *", "3,18,33,48 * * * *")
SOURCES = ("profile", "games", "friends")
KEPT = ("profile", "games", "achieved", "history", "friends", "friend", "feed", "status", "shown")

# --- the plugin's pace; every figure is a number of seconds unless it says otherwise ---
OWNED_EVERY = 3 * 3600  # GetOwnedGames (the day last played) at most this often
PLAYING_GAP = 10 * 60  # the game on now: its achievements at most this often
RECENT_GAP = 2 * 3600  # the other games of the last two weeks
NO_STATS_FOR = 30 * 86400  # a game with no stats is not asked again for this long
NO_ACHIEVEMENTS_FOR = 7 * 86400  # a game with stats but no achievements, likewise
KEEP_GAMES = 60 * 86400  # what was kept of a game not played for this long is dropped
LIST_EVERY = 6 * 3600  # the friend list
DEEP_EVERY = 55 * 60  # a friend's own achievements: one round an hour
FRIEND_RECENT_EVERY = 6 * 3600  # a friend's last two weeks
ACTIVE_WITHIN = 3 * 3600  # a friend seen this recently is worth looking at
PRIVATE_FOR = 24 * 3600  # a friend whose details are private is not asked again for this long
PAUSE_AFTER_LIMIT = 30 * 60  # Steam said "slow down" (429): no call for this long
MAX_FRIENDS = 300  # friends read from the list: three calls of 100 each time
FRIEND_CAP = 5  # friends whose achievements a round asks about
FRIEND_APP_CAP = 2  # games of each, among those you both played lately
GAME_CAP = 12  # rows of Recently played, and games whose achievements are compared
SEED_DAYS = 14  # a game seen for the first time brings the last two weeks' achievements, no older
FRIEND_SEED_DAYS = 2
SEED_CAP = 10
HISTORY_CAP = 20
YOU_ROWS = 8
FRIEND_ROWS = 10
STAY = timedelta(days=3)  # a card the plugin stops refreshing leaves Home after this
SHORT = 32  # the longest a List row's figure may be

WORDS = {
    "key": "Steam didn't accept the key. Check it in this plugin's settings.",
    "name": "Steam doesn't know that profile name. Check it in this plugin's settings.",
    "profile": "Your Steam profile isn't public, so Steam shares nothing about it. Set it to public"
    " under Privacy Settings in Steam.",
    "games": "Your game details aren't public. Set Game details to public under Privacy Settings"
    " in Steam.",
    "friends": "Your friends list isn't public, so friends can't be shown. Set it to public under"
    " Privacy Settings in Steam.",
    "down": "Steam isn't answering right now. It will try again soon.",
}
STATES = {0: "Offline", 1: "Online", 2: "Busy", 3: "Away", 4: "Away", 5: "Online", 6: "Online"}
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class SteamError(Exception):
    """Plain words for the owner (the plugin's page shows them): no key, address or code."""

    for_owner = True


class Problem(Exception):
    """Why a call did not give what it was asked for."""

    kind = "down"


class KeyRefused(Problem):
    kind = "key"


class UnknownName(Problem):
    kind = "name"


class Private(Problem):
    kind = "private"  # the flow that asked says whose: the profile, the game details or the friends


class NoStats(Problem):
    kind = "nostats"


class Down(Problem):
    kind = "down"

    def __init__(self, slow=False):
        super().__init__()
        self.slow = slow  # Steam said 429: wait before asking again


# --- the wire: only api.steampowered.com, only GET, the key only in the query ---


def _fetch(path, params, key=None):
    """One GET of ``API/<path>/`` as parsed JSON. A refused call raises a :class:`Problem` saying
    why in a word; nothing raised carries the address, which holds the key."""
    query = {**params, "format": "json"}
    if key:
        query["key"] = key
    request = urllib.request.Request(
        f"{API}/{path}/?{urllib.parse.urlencode(query)}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as error:
        raise _refusal(error.code, _read(error)) from None
    except (urllib.error.URLError, OSError, ValueError):
        raise Down() from None
    if len(body) > MAX_BODY:
        raise Down()
    try:
        data = json.loads(body)
    except ValueError:
        raise Down() from None
    if not isinstance(data, dict):
        raise Down()
    return data


def _read(error):
    try:
        return error.read(65536)
    except (OSError, ValueError):
        return b""


def _refusal(status, body):
    """The :class:`Problem` for an HTTP status. A wrong key is a 403 with an HTML page, a private
    profile a 403 with JSON that says so, a private friend list a 401, a game with no stats a
    400."""
    if status == 400:
        return NoStats()
    if status == 401:
        return Private()
    if status == 403:
        try:
            json.loads(body)
        except ValueError:
            return KeyRefused()
        return Private()
    return Down(slow=status == 429)


# --- small readers of what Steam says, which is untrusted ---


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _picture(value):
    """An https picture on one of Steam's own image hosts, else nothing."""
    parts = urllib.parse.urlsplit(value) if isinstance(value, str) and len(value) <= 300 else None
    host = (parts.hostname or "") if parts else ""
    ok = (
        parts
        and parts.scheme == "https"
        and any(host == h or host.endswith("." + h) for h in PICTURE_HOSTS)
    )
    return value if ok else None


def _icon(value):
    """A game icon's name in the API: 40 hex digits, never anything that could shape an address."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _percent(value):
    try:
        found = float(value)
    except (TypeError, ValueError):
        return None
    return found if 0 <= found <= 100 else None


def _short(text, limit=SHORT):
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# --- what is kept (plugin records), read once per run and written through ---


class Store:
    def __init__(self, ctx):
        self.ctx = ctx
        self.loaded = {}

    def all(self, collection):
        if collection not in self.loaded:
            rows = self.ctx.query_records(collection, limit=200)
            self.loaded[collection] = {row.id: row.data for row in rows}
        return self.loaded[collection]

    def get(self, collection, record_id):
        return self.all(collection).get(record_id)

    def put(self, collection, record_id, data):
        self.ctx.put_record(collection, data, record_id=record_id)
        self.all(collection)[record_id] = data

    def drop(self, collection, record_id):
        if self.all(collection).pop(record_id, None) is not None:
            self.ctx.delete_record(collection, record_id)


# --- one run ---


def handle(ctx, trigger, payload):
    if trigger["type"] == "action":
        return Run(ctx, force=True).go(("presence", "games", "friends"))
    jobs = {CRON_PRESENCE: ("presence",), CRON_GAMES: ("games",), CRON_FRIENDS: ("friends",)}
    return Run(ctx, force=False).go(jobs.get(trigger.get("expr"), ()))


class Run:
    def __init__(self, ctx, force):
        self.ctx = ctx
        self.force = force
        self.now = int(ctx.at.timestamp())
        self.zone = ctx.policy.timezone
        self.store = Store(ctx)
        held = self.store.get("status", "status") or {}
        self.status = {s: held.get(s) for s in SOURCES}
        self.pause_until = held.get("pause_until", 0)
        self.key = None
        self.sid = None
        self.calls = 0
        self.fatal = None
        self.downs = 0

    def go(self, jobs):
        asked = 0
        try:
            self.key = _valid_key(self.ctx.config.get("api_key"))
            self.sid = self.steam_id()
            for source in SOURCES:  # a fixed key or name clears its words from every block at once
                if self.status[source] in ("key", "name"):
                    self.status[source] = None
        except Problem as problem:
            self.fail(problem)
            jobs = ()
        for job in jobs:
            if self.fatal:
                break
            asked += 1
            self.flow(job)
        self.store.put("status", "status", self.saved_status())
        self.render()
        if self.fatal:
            raise SteamError(WORDS[self.fatal.kind])
        if asked and self.downs == asked:
            raise SteamError(WORDS["down"])
        return {"calls": self.calls} if self.calls else None

    def saved_status(self):
        return {**self.status, "pause_until": self.pause_until}

    def fail(self, problem):
        if isinstance(problem, KeyRefused | UnknownName):
            self.fatal = problem
            for source in SOURCES:
                self.status[source] = problem.kind

    def flow(self, name):
        source = "friends" if name == "friends" else "profile" if name == "presence" else "games"
        self.status[source] = None
        try:
            getattr(self, name)()
        except Private:
            self.status[source] = "friends" if name == "friends" else self.private_kind()
        except Down as down:
            self.status[source] = "down"
            self.downs += 1
            if down.slow:
                self.pause_until = self.now + PAUSE_AFTER_LIMIT
        except Problem as problem:
            if isinstance(problem, KeyRefused | UnknownName):
                self.fail(problem)
            else:  # a refusal nobody expected from this call is Steam not answering as it should
                self.status[source] = "down"
                self.downs += 1

    def private_kind(self):
        held = self.store.get("profile", "profile")
        return "profile" if held and held["visible"] != 3 else "games"

    def get(self, path, **params):
        if self.pause_until > self.now:
            raise Down()
        self.calls += 1
        return _fetch(path, params, None if path.endswith("PercentagesForApp/v2") else self.key)

    # -- who --

    def steam_id(self):
        """The owner's SteamID64: written as one, taken from a profile address, or a custom name
        that Steam resolves once and the plugin keeps. A new setting starts the records afresh."""
        text = str(self.ctx.config.get("profile") or "").strip()
        found = re.fullmatch(r"\d{17}", text) or re.search(
            r"steamcommunity\.com/profiles/(\d{17})", text
        )
        kept = self.store.get("identity", "identity")
        if found:
            return self.know(found.group(1) if found.groups() else text, text, kept)
        name = re.search(r"steamcommunity\.com/id/([^/?#\s]+)", text)
        name = name.group(1) if name else text.strip("/")
        if kept and kept["profile"] == text:
            return kept["steamid"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", name):
            raise UnknownName()
        answer = self.get("ISteamUser/ResolveVanityURL/v1", vanityurl=name).get("response")
        answer = answer if isinstance(answer, dict) else {}
        steamid = str(answer.get("steamid") or "")
        if answer.get("success") != 1 or not re.fullmatch(r"\d{17}", steamid):
            raise UnknownName()
        return self.know(steamid, text, kept)

    def know(self, steamid, text, kept):
        if kept is None or kept["steamid"] != steamid:
            for collection in KEPT:  # another account: nothing of the last one stays
                for record_id in list(self.store.all(collection)):
                    self.store.drop(collection, record_id)
            self.status = dict.fromkeys(SOURCES)
        if kept is None or kept["profile"] != text or kept["steamid"] != steamid:
            self.store.put("identity", "identity", {"profile": text, "steamid": steamid})
        return steamid

    # -- the profile: GetPlayerSummaries, one call --

    def presence(self):
        data = self.get("ISteamUser/GetPlayerSummaries/v2", steamids=self.sid)
        players = (data.get("response") or {}).get("players") or []
        if not players or not isinstance(players[0], dict):
            raise UnknownName()
        me = players[0]
        before = self.store.get("profile", "profile") or {}
        visible = _int(me.get("communityvisibilitystate"), 1)
        appid = _int(me.get("gameid"))
        playing = bool(appid) and appid < 2**31
        named = _text(me.get("gameextrainfo"), 200) if playing else None
        named = named or (self.game_name(appid) if playing else None)
        same = playing and before.get("appid") == appid
        held = {
            "read_at": self.now,
            "name": _text(me.get("personaname"), 100) or "Steam",
            "state": _int(me.get("personastate"), 0),
            "visible": visible,
            "appid": appid if playing else None,
            "game": (named or "a game") if playing else None,
            "since": (before.get("since") or self.now) if same else (self.now if playing else None),
            "lastlogoff": _int(me.get("lastlogoff")) or None,
        }
        avatar = _picture(me.get("avatarfull") or me.get("avatarmedium"))
        if avatar:
            held["avatar"] = avatar
        self.store.put("profile", "profile", held)
        if visible != 3:
            self.status["profile"] = "profile"
            return
        watch = (appid, named) if playing else (before.get("appid"), before.get("game"))
        if watch[0] and watch[0] < 2**31:  # what is on now, or what has just ended
            self.watch(watch[0], watch[1] or f"App {watch[0]}", PLAYING_GAP if playing else 0)

    def game_name(self, appid):
        for g in (self.store.get("games", "games") or {}).get("games", []):
            if g["appid"] == appid:
                return g["name"]
        return None

    def watch(self, appid, game, gap):
        """The achievements of one game, outside the cadence of the two weeks' round: the one on
        now every ``PLAYING_GAP``, and the one that has just ended once more, at once."""
        try:
            self.mine(appid, game, gap)
            self.status["games"] = None
        except Private:
            self.status["games"] = self.private_kind()
        except Down:
            pass  # the next run tries again; the profile line does not depend on it

    # -- the last two weeks: GetRecentlyPlayedGames, GetOwnedGames, then each game's achievements --

    def games(self):
        held = self.store.get("games", "games") or {}
        data = self.get("IPlayerService/GetRecentlyPlayedGames/v1", steamid=self.sid)
        answer = data.get("response")
        answer = answer if isinstance(answer, dict) else {}
        if "total_count" not in answer and "games" not in answer:  # Steam sends nothing at all
            raise Private()  # when the game details are private
        listed = [g for g in answer.get("games") or [] if isinstance(g, dict)][: GAME_CAP * 2]
        before = {g["appid"]: g for g in held.get("games", [])}
        owned_at = held.get("owned_at", 0)
        last, icons = {}, {}
        wanted = [g for g in listed if _int(g.get("appid")) not in before]
        if listed and (self.force or self.now - owned_at >= OWNED_EVERY or wanted):
            owned = self.get(
                "IPlayerService/GetOwnedGames/v1",
                steamid=self.sid, include_appinfo=1, include_played_free_games=1,
            )  # fmt: skip
            for g in (owned.get("response") or {}).get("games") or []:
                if not isinstance(g, dict):
                    continue
                if _int(g.get("rtime_last_played"), 0) > 0:
                    last[_int(g.get("appid"))] = _int(g["rtime_last_played"])
                if _icon(g.get("img_icon_url")):
                    icons[_int(g.get("appid"))] = g["img_icon_url"]
            owned_at = self.now
        me = self.store.get("profile", "profile") or {}
        rows = []
        for g in listed:
            appid, total = _int(g.get("appid")), _int(g.get("playtime_forever"), 0)
            if not appid:
                continue
            kept = before.get(appid)
            played = last.get(appid) or (kept or {}).get("last_played")
            if kept and total > kept["minutes_total"]:
                played = max(played or 0, self.now)  # its hours grew since the last read
            if me.get("appid") == appid:
                played = self.now
            row = {
                "appid": appid,
                "name": _text(g.get("name"), 200) or f"App {appid}",
                "minutes_2w": _int(g.get("playtime_2weeks"), 0),
                "minutes_total": total,
                "last_played": played,
            }
            icon = next(
                (
                    h
                    for h in (g.get("img_icon_url"), icons.get(appid), (kept or {}).get("icon"))
                    if _icon(h)
                ),
                None,
            )
            if icon:
                row["icon"] = icon
            rows.append(row)
        rows.sort(key=lambda r: -(r["last_played"] or 0))
        rows = rows[:GAME_CAP]
        self.store.put("games", "games", {"read_at": self.now, "owned_at": owned_at, "games": rows})
        self.forget_old(rows)
        for row in rows:
            try:
                self.mine(row["appid"], row["name"], RECENT_GAP)
            except Down:
                break  # the list is read; the rest of the games wait for the next round

    def forget_old(self, rows):
        current = {f"ach-{r['appid']}" for r in rows}
        for record_id, data in list(self.store.all("achieved").items()):
            if record_id not in current and data["checked"] < self.now - KEEP_GAMES:
                self.store.drop("achieved", record_id)

    # -- achievements: compare what Steam says with what was kept --

    def mine(self, appid, game, gap):
        record_id = f"ach-{appid}"
        kept = self.store.get("achieved", record_id)
        if (
            kept
            and not self.force
            and (kept.get("skip_until", 0) > self.now or self.now - kept["checked"] < gap)
        ):
            return
        state, events = self.compare(self.sid, appid, game, kept, SEED_DAYS)
        self.store.put("achieved", record_id, {"appid": appid, **state})
        if not events:
            return
        self.decorate(events)
        held = self.store.get("history", "history") or {"items": []}
        items = {(e["app"], e["api"]): e for e in held["items"]}
        items.update({(e["app"], e["api"]): e for e in events})
        newest = sorted(items.values(), key=lambda e: -e["time"])[:HISTORY_CAP]
        self.store.put("history", "history", {"items": newest})

    def compare(self, steamid, appid, game, kept, seed_days):
        """One GetPlayerAchievements call: the state to keep and the unlocks it brought. A game
        asked for the first time brings only those of the last ``seed_days`` days (the rest is
        recorded as known); after that, whatever was not in ``seen`` before."""
        try:
            data = self.get(
                "ISteamUserStats/GetPlayerAchievements/v1",
                steamid=steamid,
                appid=appid,
                l="english",
            )
        except NoStats:
            return {"checked": self.now, "seen": {}, "skip_until": self.now + NO_STATS_FOR}, []
        stats = data.get("playerstats")
        rows = stats.get("achievements") if isinstance(stats, dict) else None
        unlocked, names = {}, {}
        for row in rows if isinstance(rows, list) else []:
            api = row.get("apiname") if isinstance(row, dict) else None
            if isinstance(api, str) and api and row.get("achieved") == 1:
                unlocked[api[:200]] = _int(row.get("unlocktime"), 0)
                names[api[:200]] = _text(row.get("name"), 200) or api[:200]
        state = {"checked": self.now, "seen": unlocked}
        if not rows:
            state["skip_until"] = self.now + NO_ACHIEVEMENTS_FOR
        if kept is None:
            since = self.now - seed_days * 86400
            fresh = [a for a, t in unlocked.items() if t and t >= since]
        else:
            fresh = [a for a in unlocked if a not in kept["seen"]]
        events = [
            {
                "app": appid,
                "game": game,
                "api": a,
                "name": names[a],
                "time": unlocked[a] or self.now,
            }
            for a in fresh
        ]
        events.sort(key=lambda e: -e["time"])
        return state, events[: SEED_CAP if kept is None else 50]

    def decorate(self, events):
        """Each unlock's icon (the game's schema) and the share of players who have it."""
        for appid in {e["app"] for e in events}:
            icons, shares = self.about(appid)
            for event in (e for e in events if e["app"] == appid):
                if event["api"] in icons:
                    event["icon"] = icons[event["api"]]
                if event["api"] in shares:
                    event["pct"] = shares[event["api"]]

    def about(self, appid):
        icons, shares = {}, {}
        try:
            data = self.get("ISteamUserStats/GetSchemaForGame/v2", appid=appid, l="english")
            game = data.get("game")
            stats = game.get("availableGameStats") if isinstance(game, dict) else None
            for a in (stats.get("achievements") if isinstance(stats, dict) else None) or []:
                icon = _picture(a.get("icon")) if isinstance(a, dict) else None
                if icon and isinstance(a.get("name"), str):
                    icons[a["name"]] = icon
        except (NoStats, Private, Down):
            pass  # the row then has the game's cover and no icon of its own
        try:
            data = self.get(
                "ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2", gameid=appid
            )
            found = data.get("achievementpercentages")
            for a in (found.get("achievements") if isinstance(found, dict) else None) or []:
                share = _percent(a.get("percent")) if isinstance(a, dict) else None
                if share is not None and isinstance(a.get("name"), str):
                    shares[a["name"]] = share
        except (NoStats, Private, Down):
            pass
        return icons, shares

    # -- friends: the list, who is playing, and now and then their achievements --

    def friends(self):
        held = self.store.get("friends", "friends") or {}
        if self.force or not held or self.now - held["read_at"] >= LIST_EVERY:
            try:
                data = self.get(
                    "ISteamUser/GetFriendList/v1", steamid=self.sid, relationship="friend"
                )
            except Private:
                self.store.put(
                    "friends", "friends", {"read_at": self.now, "ids": [], "private": True}
                )
                raise
            listed = (data.get("friendslist") or {}).get("friends") or []
            ids = [str(f["steamid"]) for f in listed if isinstance(f, dict) and f.get("steamid")]
            held = {**held, "read_at": self.now, "ids": ids[:MAX_FRIENDS], "private": False}
        elif held.get("private"):
            raise Private()
        ids = held["ids"]
        players = []
        for start in range(0, len(ids), 100):
            data = self.get(
                "ISteamUser/GetPlayerSummaries/v2", steamids=",".join(ids[start : start + 100])
            )
            players += [
                p for p in (data.get("response") or {}).get("players") or [] if isinstance(p, dict)
            ]
        playing, active = [], []
        for p in players:
            who = {
                "id": str(p.get("steamid")),
                "name": _text(p.get("personaname"), 100) or "A friend",
            }
            avatar = _picture(p.get("avatarfull") or p.get("avatarmedium"))
            if avatar:
                who["avatar"] = avatar
            appid = _int(p.get("gameid"))
            if appid:
                game = _text(p.get("gameextrainfo"), 200) or "a game"
                playing.append({**who, "appid": appid if appid < 2**31 else None, "game": game})
            elif (
                _int(p.get("personastate"), 0) != 0
                or (_int(p.get("lastlogoff"), 0) or 0) >= self.now - ACTIVE_WITHIN
            ):
                active.append((_int(p.get("lastlogoff"), 0) or 0, who))
        playing.sort(key=lambda f: f["name"].lower())
        active = [w for _, w in sorted(active, key=lambda a: -a[0])]
        held = {**held, "playing": playing[:50], "active": active[:50], "summaries_at": self.now}
        if self.force or self.now - held.get("checked_at", 0) >= DEEP_EVERY:
            held["checked_at"] = self.now
            self.store.put("friends", "friends", held)
            self.deep(playing, active)
        else:
            self.store.put("friends", "friends", held)

    def deep(self, playing, active):
        """Their achievements, only in games you both played lately, a few friends a round."""
        mine = {g["appid"]: g for g in (self.store.get("games", "games") or {}).get("games", [])}
        if not mine:
            return
        asked = self.store.all("friend")
        pool = sorted(
            [*playing, *active], key=lambda f: asked.get(f"fr-{f['id']}", {}).get("checked", 0)
        )
        for friend in pool[:FRIEND_CAP]:
            self.friend(friend, mine)

    def friend(self, friend, mine):
        record_id = f"fr-{friend['id']}"
        rec = self.store.get("friend", record_id) or {"id": friend["id"], "checked": 0, "apps": {}}
        if rec.get("private_until", 0) > self.now:
            return
        events = []
        try:
            if self.force or self.now - rec.get("recent_at", 0) >= FRIEND_RECENT_EVERY:
                data = self.get("IPlayerService/GetRecentlyPlayedGames/v1", steamid=friend["id"])
                answer = data.get("response")
                answer = answer if isinstance(answer, dict) else {}
                if "total_count" not in answer and "games" not in answer:
                    raise Private()
                theirs = [g for g in answer.get("games") or [] if isinstance(g, dict)]
                theirs.sort(key=lambda g: -_int(g.get("playtime_2weeks"), 0))
                rec["recent"] = [a for a in (_int(g.get("appid")) for g in theirs) if a][:100]
                rec["recent_at"] = self.now
            for appid in [a for a in rec.get("recent", []) if a in mine][:FRIEND_APP_CAP]:
                kept = rec["apps"].get(str(appid))
                if kept and not self.force and kept.get("skip_until", 0) > self.now:
                    continue
                state, found = self.compare(
                    friend["id"], appid, mine[appid]["name"], kept, FRIEND_SEED_DAYS
                )
                rec["apps"][str(appid)] = state
                events += [{**e, "who": friend["id"], "who_name": friend["name"]} for e in found]
        except Private:
            rec["private_until"] = self.now + PRIVATE_FOR
        except Down:
            self.store.put("friend", record_id, {**rec, "checked": self.now})
            raise
        rec["checked"] = self.now
        for old in sorted(rec["apps"], key=lambda a: rec["apps"][a]["checked"])[:-20]:
            del rec["apps"][old]  # a friend's list of games is kept to the last 20
        self.store.put("friend", record_id, rec)
        if events:
            self.decorate(events)
            feed = self.store.get("feed", "feed") or {"items": []}
            items = {(e["who"], e["app"], e["api"]): e for e in feed["items"]}
            items.update({(e["who"], e["app"], e["api"]): e for e in events})
            newest = sorted(items.values(), key=lambda e: -e["time"])[:HISTORY_CAP]
            self.store.put("feed", "feed", {"items": newest})

    # -- drawing: from what is kept, every run; a block that did not change is not published --

    def render(self):
        blocks = {
            PROFILE: self.profile_block(),
            RECENT: self.recent_block(),
            ACTIVITY: self.activity_block(),
        }
        shown = dict(self.store.get("shown", "shown") or {})
        today = self.ctx.at.date().isoformat()
        changed = False
        for surface_id, components in blocks.items():
            if components is None:
                gone = self.ctx.remove_surface(surface_id)
                changed = (shown.pop(surface_id, None) is not None) or gone or changed
                continue
            digest = hashlib.sha1(json.dumps([components, today]).encode()).hexdigest()
            if shown.get(surface_id) == digest:
                continue
            at = (self.ctx.at + STAY).astimezone(UTC).isoformat(timespec="seconds")
            self.ctx.publish_surface(
                "glance", components, surface_id=surface_id, expires_at=at.replace("+00:00", "Z")
            )
            shown[surface_id] = digest
            changed = True
        if changed:
            self.store.put("shown", "shown", shown)

    def problem(self, source, read_at, has_data):
        """A plain sentence for the block, or None when the source is fine."""
        kind = self.status.get(source)
        if not kind:
            return None
        if kind == "down":
            words = WORDS["down"]
            if read_at:
                words += f" Showing what it read {self.age(read_at)} ago."
            return {"id": "problem", "component": "SourceHealthBadge", "source": "Steam",
                    "status": "degraded" if has_data else "failing", "detail": words}  # fmt: skip
        return {"id": "problem", "component": "Text", "variant": "caption", "tone": "failed",
                "text": WORDS[kind]}  # fmt: skip

    def profile_block(self):
        me = self.store.get("profile", "profile")
        note = self.problem("profile", me and me["read_at"], bool(me))
        if me is None:
            return _card("Steam", None, [note]) if note else None
        playing = bool(me.get("appid") and me.get("game"))
        seen = me.get("lastlogoff")
        if playing:
            line = f"Playing {me['game']} since {self.when(me['since'] or me['read_at'])}"
            status = "Playing"
        elif me["state"] == 0:
            line = f"Last seen {self.when(seen, 'today')}" if seen else "Offline"
            status = f"{self.age(seen)} ago" if seen else "Offline"
        else:
            line = status = STATES.get(me["state"], "Online")
        row = {"title": me["name"], "caption": line}
        if me.get("avatar"):
            row["image"] = {"url": me["avatar"], "description": f"{me['name']}'s avatar"}
        who = {"id": "who", "component": "List", "items": [row]}
        return _card("Steam", status, [who, *([note] if note else [])])

    def recent_block(self):
        held = self.store.get("games", "games")
        rows = [self.game_row(g) for g in (held or {}).get("games", [])]
        note = self.problem("games", held and held["read_at"], bool(rows))
        if not rows and not note:
            return None
        parts = []
        if rows:
            parts.append({"id": "games", "component": "List", "items": rows,
                          **({"showFirst": 5} if len(rows) > 5 else {})})  # fmt: skip
        return _card(
            "Recently played",
            "Last two weeks" if rows else None,
            [*parts, *([note] if note else [])],
        )

    def game_row(self, g):
        figures = [f"{_hours(g['minutes_2w'])} in two weeks"]
        if g.get("last_played"):
            figures.append(self.day(g["last_played"]))
        picture = {"url": self.game_picture(g["appid"]), "description": g["name"]}
        return {"title": g["name"], "figures": figures, "image": picture}

    def game_picture(self, appid):
        """The game's square icon; the wide header only when Steam named none."""
        for g in (self.store.get("games", "games") or {}).get("games", []):
            if g["appid"] == appid and g.get("icon"):
                return ICON.format(appid, g["icon"])
        return COVER.format(appid)

    def activity_block(self):
        history = (self.store.get("history", "history") or {"items": []})["items"]
        friends = self.store.get("friends", "friends") or {}
        feed = (self.store.get("feed", "feed") or {"items": []})["items"]
        you = [self.unlock_row(e, show_game=True) for e in history[:YOU_ROWS]]
        them = [self.playing_row(f) for f in friends.get("playing", [])[:FRIEND_ROWS]]
        them += [
            self.unlock_row(e, who=e["who_name"]) for e in feed[: max(FRIEND_ROWS - len(them), 3)]
        ]
        you_note = self.problem("games", None, bool(you))
        friends_note = self.problem("friends", friends.get("read_at"), bool(them))
        if not (you or them or you_note or friends_note):
            return None
        tabs, bodies = [], []
        for label, tab, rows, note, nothing in (
            ("You", "you", you, you_note, "No achievements unlocked lately."),
            (
                "Friends",
                "friends",
                them[:FRIEND_ROWS],
                friends_note,
                "No friends playing right now.",
            ),
        ):
            children = []
            if note:
                bodies.append({**note, "id": f"{tab}_problem"})
                children.append(f"{tab}_problem")
            if rows:
                bodies.append({"id": f"{tab}_list", "component": "List", "items": rows,
                               **({"showFirst": 5} if len(rows) > 5 else {})})  # fmt: skip
                children.append(f"{tab}_list")
            elif not note:
                bodies.append(
                    {
                        "id": f"{tab}_none",
                        "component": "Text",
                        "variant": "caption",
                        "text": nothing,
                    }
                )
                children.append(f"{tab}_none")
            bodies.append({"id": f"{tab}_tab", "component": "Column", "children": children})
            tabs.append({"label": label, "child": f"{tab}_tab"})
        return _card(
            "Steam activity", None, [{"id": "tabs", "component": "Tabs", "tabs": tabs}], bodies
        )

    def unlock_row(self, e, show_game=False, who=None):
        title = f"{who} unlocked {e['name']}" if who else e["name"]
        figures = [
            _short(e["game"]),
            self.age(e["time"]) + " ago"
            if e["time"] > self.now - 30 * 86400
            else self.day(e["time"]),
        ]
        if "pct" in e:
            figures.append(f"{_share(e['pct'])} have it")
        picture = e.get("icon") or self.game_picture(e["app"])
        return {"title": title, "figures": figures[:4],
                "image": {"url": picture, "description": f"{e['game']}"}}  # fmt: skip

    def playing_row(self, f):
        row = {"title": f["name"], "figures": [_short(f"Playing {f['game']}")]}
        if f.get("avatar"):
            row["image"] = {"url": f["avatar"], "description": f"{f['name']}'s avatar"}
        elif f.get("appid"):
            row["image"] = {"url": self.game_picture(f["appid"])}
        return row

    # -- the owner's time, in words --

    def local(self, stamp):
        return datetime.fromtimestamp(stamp, UTC).astimezone(self.zone)

    def day(self, stamp):
        then, today = self.local(stamp), self.local(self.now)
        gap = (today.date() - then.date()).days
        if gap == 0:
            return "Today"
        if gap == 1:
            return "Yesterday"
        text = f"{then.day} {MONTHS[then.month - 1]}"
        return text if then.year == today.year else f"{text} {then.year}"

    def when(self, stamp, today=""):
        """A moment as a person says it: *13:40* (``today`` goes before it), *yesterday 13:40*,
        else the date."""
        clock = self.local(stamp).strftime("%H:%M")
        day = self.day(stamp)
        if day == "Today":
            return f"{today} {clock}".strip()
        return f"yesterday {clock}" if day == "Yesterday" else day

    def age(self, stamp):
        seconds = max(self.now - stamp, 0)
        for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
            if seconds >= size:
                return f"{seconds // size} {unit}"
        return "1 min"


def _valid_key(key):
    key = key.strip() if isinstance(key, str) else ""
    if not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
        raise KeyRefused()
    return key


def _hours(minutes):
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes / 60:.1f}".removesuffix(".0") + " h"


def _share(percent):
    if percent < 1:
        return "<1 %"
    return (f"{percent:.1f}".removesuffix(".0") if percent < 10 else f"{round(percent)}") + " %"


def _card(title, status, children, extra=()):
    """A block: its title and status (the block's head), then ``children``."""
    parts = [{"id": "title", "component": "Text", "variant": "title", "text": title}]
    if status:
        parts.append({"id": "status", "component": "Text", "variant": "caption", "text": status})
    order = [p["id"] for p in parts] + [c["id"] for c in children]
    return [{"id": "root", "component": "Column", "children": order}, *parts, *children, *extra]
