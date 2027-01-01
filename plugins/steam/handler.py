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

A game's card (PPL.7), in a note, from the same official API and the same key:

* **The card** (view ``game``, the ``block`` trigger): the game's wide header, ``hours played ·
  last played``, an **Achievements** meter (unlocked of total), a row of **your rarest unlocked
  achievements** that scrolls sideways (icon, name, the share of players who have it) and *Open on
  Steam*. A game with no achievements has the card without the meter and the row, and says so.
  Steam gives no reviews and no screenshots, and none is read: the review is what the owner writes.
* **The ``@`` menu** (``mentions``): the owner's library, the game most recently played first, each
  with its square icon and the card to place; opened in the bar with no words, the games played
  most recently. The library is read once and kept
  (``LIBRARY_MENU_AGE``), so typing asks Steam nothing in the meantime.
* **The assistant** (tool ``game_card``): when a capture says the owner finished or played a game
  it names it, the plugin matches the title against the library (never guessing) and answers the
  card. Steam has no write API, so nothing is recorded outside the note.
* **The cron** (every four hours) draws every placed card again from what Steam says now.

How it is laid out: the Steam client (``_fetch``) knows the wire, ``Store`` keeps records, ``Run``
holds one run's state and flows (``presence``, ``games``, ``friends``, the library and a game's
card data) and the ``*_block`` and ``_game_components`` functions draw. A flow that fails records
*why* in ``status``; the blocks say it in plain words, so a private profile or a bad key never
shows as a stack or a code.

Calls stay far inside Steam's 100,000 a day per key: README.md counts them.
"""

import difflib
import hashlib
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

API = "https://api.steampowered.com"
COVER = "https://cdn.cloudflare.steamstatic.com/steam/apps/{}/header.jpg"  # wide: a card's head
STORE = "https://store.steampowered.com/app/{}"  # a link out, which needs no grant
ICON = "https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/{}/{}.jpg"
USER_AGENT = "GlueOS-steam/0.3.0"
TIMEOUT_SECONDS = 8
CHECK_TIMEOUT = 6  # the settings page's check: two calls at most, under the server's 15 s
MAX_BODY = 12 * 1024 * 1024  # a big library's GetOwnedGames is about 1 MB
PICTURE_HOSTS = ("steamstatic.com", "akamaihd.net", "steamcommunity.com", "steampowered.com")

PROFILE, RECENT, ACTIVITY = ("plugin:steam:profile", "plugin:steam:recent", "plugin:steam:activity")
CRON_PRESENCE, CRON_GAMES, CRON_FRIENDS = ("*/5 * * * *", "7,37 * * * *", "3,18,33,48 * * * *")
CRON_CARDS = "17 */4 * * *"  # the cards placed in notes, drawn again
ID, VIEW = "steam", "game"
SOURCES = ("profile", "games", "friends")
KEPT = ("profile", "games", "achieved", "history", "friends", "friend", "feed", "status", "shown",
        "library", "apps")  # fmt: skip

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

# --- a game's card, the ``@`` menu and the assistant's tool (PPL.7) ---
LIBRARY_MENU_AGE = 6 * 3600  # the ``@`` menu reads the kept library unless it is older than this
LIBRARY_CARD_AGE = 15 * 60  # a card is drawn from a library no older than this, a cron run's too
LIBRARY_PRIVATE_AGE = 5 * 60  # a library Steam showed as private is asked again soon
LIBRARY_CAP = 3000  # games kept of a library: those played last come first
APP_EVERY = 24 * 3600  # a game's icons and shares of players are read again after this
MENTION_SECONDS = 1.5  # inside GLUEOS_MENTIONS_TIMEOUT_SEC (2 s), which drops a slow plugin
MENU_ROWS = 5  # the most a mentions answer may hold
RARE_ROWS = 8  # your rarest achievements on a card
CARDS_PER_RUN = 40  # games whose cards one cron run draws again
CANDIDATES = 5
ACH_CAP = 1000  # achievements of one game kept in a game's cache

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


def _fetch(path, params, key=None, timeout=TIMEOUT_SECONDS):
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
        with urllib.request.urlopen(request, timeout=timeout) as response:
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
    kind = trigger["type"]
    if kind == "check":  # the settings page, settings typed or saved: reads only, keeps nothing
        return check(ctx)
    if kind == "mentions":
        return mentions(ctx, payload)
    if kind == "block":
        return draw_block(ctx, payload)
    if kind == "tool":
        return game_card(ctx, payload)
    if kind == "action":
        return Run(ctx, force=True).go(("presence", "games", "friends"))
    if trigger.get("expr") == CRON_CARDS:
        return keep_cards(ctx)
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
        self.timeout = TIMEOUT_SECONDS
        self.cards = {}  # appid -> what its card is drawn from, for this run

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
        key = None if path.endswith("PercentagesForApp/v2") else self.key
        return _fetch(path, params, key, self.timeout)

    # -- who --

    def steam_id(self):
        """The owner's SteamID64: written as one, taken from a profile address, or a custom name
        that Steam resolves once and the plugin keeps. A new setting starts the records afresh."""
        text = str(self.ctx.config.get("profile") or "").strip()
        steamid, name = _profile(text)
        kept = self.store.get("identity", "identity")
        if steamid:
            return self.know(steamid, text, kept)
        if kept and kept["profile"] == text:
            return kept["steamid"]
        answer = self.get("ISteamUser/ResolveVanityURL/v1", vanityurl=name)
        return self.know(_resolved(answer), text, kept)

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
            self.keep_library(owned.get("response") or {})  # one call, two readers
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
            events_of = [e for e in events if e["app"] == appid]
            icons, shares = self.about(appid, need=[e["api"] for e in events_of])
            for event in events_of:
                if event["api"] in icons:
                    event["icon"] = icons[event["api"]]
                if event["api"] in shares:
                    event["pct"] = shares[event["api"]]

    def about(self, appid, strict=False, need=()):
        """``(icons, shares)`` of a game's achievements, by apiname: the icon of each (the game's
        schema) and the share of players who have it. Kept ``APP_EVERY``, so a card and an unlock
        ask Steam once a day between them. ``strict``: Steam not answering raises :class:`Down`
        instead of drawing what is missing as nothing (and nothing is kept then either). ``need``:
        achievements that must be in what is kept (a game's update brings new ones), else it is
        read again."""
        kept = self.store.get("apps", f"app-{appid}")
        if (
            kept
            and self.now - kept["read_at"] < APP_EVERY
            and all(a in kept["icons"] or a in kept["shares"] for a in need)
        ):
            return kept["icons"], kept["shares"]
        icons, shares, whole = {}, {}, True
        try:
            data = self.get("ISteamUserStats/GetSchemaForGame/v2", appid=appid, l="english")
            game = data.get("game")
            stats = game.get("availableGameStats") if isinstance(game, dict) else None
            for a in (stats.get("achievements") if isinstance(stats, dict) else None) or []:
                icon = _picture(a.get("icon")) if isinstance(a, dict) else None
                if icon and isinstance(a.get("name"), str):
                    icons[a["name"][:200]] = icon
        except (NoStats, Private):
            pass  # the row then has the game's cover and no icon of its own
        except Down:
            if strict:
                raise
            whole = False
        try:
            data = self.get(
                "ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2", gameid=appid
            )
            found = data.get("achievementpercentages")
            for a in (found.get("achievements") if isinstance(found, dict) else None) or []:
                share = _percent(a.get("percent")) if isinstance(a, dict) else None
                if share is not None and isinstance(a.get("name"), str):
                    shares[a["name"][:200]] = share
        except (NoStats, Private):
            pass
        except Down:
            if strict:
                raise
            whole = False
        if whole:
            self.store.put(
                "apps",
                f"app-{appid}",
                {"read_at": self.now, "icons": dict(list(icons.items())[:ACH_CAP]),
                 "shares": dict(list(shares.items())[:ACH_CAP])},
            )  # fmt: skip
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

    # -- the library and what a game's card is drawn from (PPL.7) --

    def ready(self):
        """The key and the owner's SteamID64, for a run that is not one of the home's flows."""
        self.key = _valid_key(self.ctx.config.get("api_key"))
        self.sid = self.steam_id()

    def slowed(self, down):
        """Steam said 429: no call for a while, and the next run knows it."""
        if down.slow:
            self.pause_until = self.now + PAUSE_AFTER_LIMIT
            self.store.put("status", "status", self.saved_status())

    def keep_library(self, answer):
        """What ``GetOwnedGames`` said, kept: every game with its name, minutes, the day last played
        and its square icon, the one played last first. Steam sends nothing at all, not even a
        count, when the game details are private: that is kept as ``private``."""
        answer = answer if isinstance(answer, dict) else {}
        if "game_count" not in answer and "games" not in answer:
            held = {"read_at": self.now, "games": [], "private": True}
        else:
            rows = []
            for g in answer.get("games") or []:
                appid = _int(g.get("appid")) if isinstance(g, dict) else None
                if not appid or not 0 < appid < 2**31:
                    continue
                row = {
                    "appid": appid,
                    "name": _text(g.get("name"), 200) or f"App {appid}",
                    "minutes": max(_int(g.get("playtime_forever"), 0), 0),
                }
                if _int(g.get("rtime_last_played"), 0) > 0:
                    row["last"] = _int(g["rtime_last_played"])
                if _icon(g.get("img_icon_url")):
                    row["icon"] = g["img_icon_url"]
                rows.append(row)
            rows.sort(key=lambda r: (-r.get("last", 0), r["name"].lower()))
            held = {"read_at": self.now, "games": rows[:LIBRARY_CAP]}
        self.store.put("library", "library", held)
        return held

    def library(self, age):
        """The owner's library as kept, unless it is older than ``age`` seconds: then Steam is
        asked once more (``Down`` when it does not answer and nothing is kept)."""
        held = self.store.get("library", "library")
        if held:
            limit = min(age, LIBRARY_PRIVATE_AGE) if held.get("private") else age
            if self.now - held["read_at"] < limit:
                return held
        try:
            data = self.get(
                "IPlayerService/GetOwnedGames/v1",
                steamid=self.sid, include_appinfo=1, include_played_free_games=1,
            )  # fmt: skip
        except Down as down:
            self.slowed(down)
            if held:
                return held  # stale beats nothing: names and hours move slowly
            raise
        except Private:
            data = {}
        return self.keep_library(data.get("response"))

    def card(self, appid):
        """What the card of a game is drawn from: its entry of the library, and its achievements
        (unlocked of total, your rarest with icon and share). Once per run for each game."""
        if appid in self.cards:
            return self.cards[appid]
        library = self.library(LIBRARY_CARD_AGE)
        game = next((g for g in library["games"] if g["appid"] == appid), None)
        data = {"appid": appid, "game": game, "note": "games" if library.get("private") else None}
        if game is not None:
            try:
                self.achievements(data)
            except Private:
                data["note"] = "games"
            except Down as down:
                self.slowed(down)
                raise
        self.cards[appid] = data
        return data

    def achievements(self, data):
        appid = data["appid"]
        try:
            answer = self.get(
                "ISteamUserStats/GetPlayerAchievements/v1",
                steamid=self.sid,
                appid=appid,
                l="english",
            )
            stats = answer.get("playerstats")
            rows = stats.get("achievements") if isinstance(stats, dict) else None
        except NoStats:
            rows = None  # a game with no stats at all
        have, total = {}, 0
        for row in rows if isinstance(rows, list) else []:
            api = row.get("apiname") if isinstance(row, dict) else None
            if isinstance(api, str) and api:
                total += 1
                if row.get("achieved") == 1:
                    have[api[:200]] = _text(row.get("name"), 200) or api[:200]
        data["total"], data["unlocked"] = total, len(have)
        if not have:
            return
        icons, shares = self.about(appid, strict=True)
        rarest = sorted((shares[a], a) for a in have if a in shares)[:RARE_ROWS]
        data["rare"] = [
            {"name": have[a], "share": share, **({"icon": icons[a]} if a in icons else {})}
            for share, a in rarest
        ]

    def played(self, stamp):
        """A day as *last played* says it: *today*, *yesterday*, *on 28 Dec*."""
        day = self.day(stamp)
        return day.lower() if day in ("Today", "Yesterday") else f"on {day}"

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


def _profile(text):
    """``(steamid, None)`` for a SteamID64 written as one or in a profile's address, else
    ``(None, name)`` for a custom name (or its address) Steam has to resolve; :class:`UnknownName`
    for what can be neither."""
    found = re.fullmatch(r"\d{17}", text) or re.search(
        r"steamcommunity\.com/profiles/(\d{17})", text
    )
    if found:
        return (found.group(1) if found.groups() else text), None
    name = re.search(r"steamcommunity\.com/id/([^/?#\s]+)", text)
    name = name.group(1) if name else text.strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,64}", name):
        raise UnknownName()
    return None, name


def _resolved(answer):
    """The SteamID64 ``ResolveVanityURL`` answered, else :class:`UnknownName`."""
    answer = answer.get("response")
    answer = answer if isinstance(answer, dict) else {}
    steamid = str(answer.get("steamid") or "")
    if answer.get("success") != 1 or not re.fullmatch(r"\d{17}", steamid):
        raise UnknownName()
    return steamid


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


# --- a game's card, the ``@`` menu and the assistant's tool (PPL.7) ---


def _owner(problem):
    """The owner's words for a :class:`Problem` a card, the menu or the tool met."""
    return SteamError(WORDS["games" if isinstance(problem, Private) else problem.kind])


def _ready(ctx):
    """A run of the library's side, set up with the key and the account, or the owner's words."""
    run = Run(ctx, force=False)
    try:
        run.ready()
    except Problem as problem:
        raise _owner(problem) from None
    return run


def _plain(text):
    """A title the way it is compared: no case, accents, marks or punctuation (*Marvel's
    Spider-Man™* is *marvels spider man*)."""
    text = unicodedata.normalize("NFKD", text.replace("™", "").replace("®", "").replace("©", ""))
    kept = (" " if not (c.isalnum() or c.isspace() or c in "'’`") else c for c in text.casefold())
    return " ".join(
        "".join(c for c in kept if c not in "'’`" and not unicodedata.combining(c)).split()
    )


def _facts(run, game):
    """*9.5 h played · last played on 28 Dec*, or what is true of a game never played."""
    if not game["minutes"]:
        return "Not played yet"
    hours = _hours(game["minutes"])
    if game.get("last"):
        return f"{hours} played · last played {run.played(game['last'])}"
    return f"{hours} played"


def mentions(ctx, payload):
    """``{entries}`` for the words the owner is typing in a note's ``@`` menu: up to five games of
    their library, the one starting with the words first and then the one played most recently,
    each with its square icon and the card to place. The library is read from the records unless
    it is old (``LIBRARY_MENU_AGE``), so a keystroke asks Steam nothing. Nothing is written but
    that cache. No words (the plugin opened in the bar): the games played most recently, quietly
    none when Steam is not set up, private or not answering."""
    plain = _plain(payload["q"])
    if not ctx.config.get("api_key"):
        return {"entries": []}
    run = _ready(ctx)
    run.timeout = MENTION_SECONDS
    try:
        library = run.library(LIBRARY_MENU_AGE)
    except Down:
        return {"entries": []}  # the menu stays quiet while Steam does not answer
    except Problem as problem:
        if not plain:
            return {"entries": []}
        raise _owner(problem) from None
    if library.get("private"):
        if not plain:
            return {"entries": []}
        raise SteamError(WORDS["games"])
    if not plain:
        found = [g for g in library["games"] if g.get("last")]
    else:
        found = [g for g in library["games"] if all(t in _plain(g["name"]) for t in plain.split())]
    found.sort(key=lambda g: (_plain(g["name"]) != plain, not _plain(g["name"]).startswith(plain)))
    entries = []
    for g in found[
        :MENU_ROWS
    ]:  # the library is kept most recently played first, and sort is stable
        if g.get("last"):
            said = f"{_hours(g['minutes'])} · played {run.played(g['last'])}"
        else:
            said = f"{_hours(g['minutes'])} · in your library" if g["minutes"] else "Not played yet"
        entry = {
            "id": f"game:{g['appid']}",
            "title": g["name"],
            "subtitle": said,
            "place": {"label": "Place its card", "view": VIEW, "params": {"appid": g["appid"]}},
        }
        if g.get("icon"):
            entry["image"] = ICON.format(g["appid"], g["icon"])
        entries.append(entry)
    return {"entries": entries}


def game_card(ctx, payload):
    """The assistant's tool: the card of a game the owner says they finished or played. The title
    is matched against the owner's library (the name as it is, then without case, accents and
    punctuation) and a game that is not exactly one of them is never guessed: the answer names the
    closest few and puts no card in the note. Steam has no write API: nothing is recorded outside
    the note."""
    run = _ready(ctx)
    try:
        library = run.library(LIBRARY_CARD_AGE)
    except Problem as problem:
        raise _owner(problem) from None
    if library.get("private"):
        raise SteamError(WORDS["games"])
    games, title = library["games"], payload["title"]
    found = [g for g in games if g["appid"] == payload.get("appid")] or _exact(games, title)
    if len(found) != 1:
        return _closest(games, title, found, payload)
    (game,) = found
    return {
        "done": f"Put the Steam card of {game['name']} in the note",
        "added": True,
        "card": {"view": VIEW, "label": game["name"][:200], "params": {"appid": game["appid"]}},
    }


def _exact(games, title):
    """The games called exactly that, else those that only differ in case, accents or marks."""
    same = [g for g in games if g["name"] == title.strip()]
    plain = _plain(title)
    return same or [g for g in games if plain and _plain(g["name"]) == plain]


def _closest(games, title, found, payload):
    """``{done, candidates}``: no single game is called that, so none is chosen. A few that are
    near it, the closest first, for the assistant to name in another call when it is sure."""
    plain, near = _plain(title), []
    for g in games:
        name = _plain(g["name"])
        score = difflib.SequenceMatcher(None, plain, name).ratio()
        if plain and (plain in name or name in plain):
            score = max(score, 0.75)
        if score >= 0.5:
            near.append((-score, -g.get("last", 0), g))
    near = [g for _, _, g in sorted(near, key=lambda n: n[:2])][:CANDIDATES]
    if len(found) > 1:
        near = found[:CANDIDATES]  # several games carry that very name: a year or the appid tells
    if near:
        how = "several games are called that" if len(found) > 1 else "the closest are"
        said = ", ".join(g["name"] for g in near[:3])
        done = f"Nothing in your Steam library is called {title}: {how} {said}"
        if len(near) == 1 and len(found) <= 1:
            done = done.replace("the closest are", "the closest is")
    else:
        done = f"Nothing in your Steam library is called {title}, and nothing is close to it"
    return {
        "done": done,
        "added": False,
        "candidates": [{"title": g["name"], "appid": g["appid"]} for g in near],
        "not_done": [k for k in ("title", "appid") if k in payload],
    }


def draw_block(ctx, payload):
    """The ``block`` trigger: the card of a block just placed in a note, or asked to draw again.
    Raises the owner's words when Steam cannot answer, so the block says so and offers Retry."""
    run = _ready(ctx)
    block = {key: payload[key] for key in ("object_id", "block_id", "params")}
    try:
        data = _draw(ctx, run, block)
    except Problem as problem:
        raise _owner(problem) from None
    named = (data["game"] or {}).get("name", "a game")
    return {"done": f"Drew the Steam card of {named}"}


def keep_cards(ctx):
    """The cron, every four hours: each card placed in a note drawn again from what Steam says
    now. One game's data serves all of its cards, at most ``CARDS_PER_RUN`` games a run, and a
    card Steam cannot answer for keeps the drawing it has."""
    placed = ctx.blocks(VIEW)
    run = _ready(ctx) if placed else None
    if run is None:
        return None
    drew = kept = 0
    for block in placed:
        if block["params"]["appid"] not in run.cards and len(run.cards) >= CARDS_PER_RUN:
            kept += 1
            continue
        try:
            _draw(ctx, run, block)
            drew += 1
        except Down:
            kept += 1
        except Problem as problem:
            raise _owner(problem) from None
    for record_id, data in list(run.store.all("apps").items()):
        if data["read_at"] < run.now - KEEP_GAMES:
            run.store.drop("apps", record_id)
    said = "one Steam card" if drew == 1 else f"{drew} Steam cards"
    return {"done": f"Drew {said} again", "drew": drew, "kept": kept, "calls": run.calls}


def _draw(ctx, run, block):
    """One placed block, filled with the card of the game as Steam says it now."""
    data = run.card(block["params"]["appid"])
    ctx.publish_surface(
        "object.block",
        _game_components(run, data),
        surface_id=f"plugin:{ID}:object.block:{block['block_id']}",
        target_object_id=block["object_id"],
    )
    return data


def _game_components(run, data):
    """The card, from ``schemas/catalog.json`` alone as the mock's *Juego en una nota* draws it:
    the game's wide header, its name and ``hours played · last played``, the Achievements meter,
    a row of your rarest unlocked ones that scrolls sideways, and *Open on Steam*. A game with no
    achievements, one that is not in the library and one whose details are private each say so in
    place of what they cannot show."""
    appid, game, note = data["appid"], data["game"], data["note"]
    name = game["name"] if game else None
    parts = [{"id": "cover", "component": "Image", "url": COVER.format(appid),
              "description": name or "The game's header on Steam"}]  # fmt: skip
    head = [{"id": "name", "component": "Text", "variant": "title", "text": name}] if name else []
    body = []
    if note:
        body.append(_quiet("note", WORDS[note], "failed"))
    elif game is None:
        body.append(_quiet("note", "This game isn't in your Steam library."))
    else:
        head.append(_quiet("facts", _facts(run, game)))
        body += _achievements_parts(data)
    if head:
        parts.append({"id": "head", "component": "Column", "children": [h["id"] for h in head],
                      "gap": "tight"})  # fmt: skip
        parts += head
    parts += body
    parts += [
        {"id": "open", "component": "Button", "variant": "borderless", "child": "open_label",
         "address": STORE.format(appid)},
        {"id": "open_label", "component": "Text", "text": "Open on Steam"},
    ]  # fmt: skip
    top = [p["id"] for p in parts if p["id"] in ("cover", "head", "meter", "rare", "note", "none")]
    return [
        {"id": "root", "component": "Column", "children": [*top, "open"], "gap": "medium"},
        *parts,
    ]  # fmt: skip


def _achievements_parts(data):
    """The meter and the row of the rarest, or the plain words for a game that has none."""
    total, unlocked = data["total"], data["unlocked"]
    if not total:
        return [_quiet("none", "This game has no achievements.")]
    parts = [{"id": "meter", "component": "Meter", "label": "Achievements", "value": unlocked,
              "max": total}]  # fmt: skip
    if not unlocked:
        return [*parts, _quiet("none", "You haven't unlocked any yet.")]
    rare = data.get("rare") or []
    if not rare:
        return [*parts, _quiet("none", "Steam shares no rarity for this game's achievements.")]
    kids, cells = [], []
    for i, r in enumerate(rare):
        cell = [f"r{i}_name", f"r{i}_share"]
        if r.get("icon"):
            cells.append({"id": f"r{i}_icon", "component": "Image", "url": r["icon"],
                          "variant": "smallFeature", "description": r["name"]})  # fmt: skip
            cell.insert(0, f"r{i}_icon")
        cells += [
            {"id": f"r{i}_name", "component": "Text", "variant": "caption", "text": r["name"]},
            {"id": f"r{i}_share", "component": "Text", "variant": "caption", "tone": "muted",
             "text": _share(r["share"])},
        ]  # fmt: skip
        cells.append({"id": f"r{i}", "component": "Column", "children": cell, "gap": "tight"})
        kids.append(f"r{i}")
    return [
        *parts,
        {"id": "rare", "component": "Column", "gap": "small",
         "children": ["rare_title", "rare_row"]},
        _quiet("rare_title", "Your rarest achievements"),
        {"id": "rare_row", "component": "Row", "children": kids, "gap": "medium",
         "overflow": "scroll", "align": "start"},
        *cells,
    ]  # fmt: skip


def _quiet(identifier, text, tone=None):
    return {"id": identifier, "component": "Text", "variant": "caption", "text": text,
            **({"tone": tone} if tone else {})}  # fmt: skip


# --- the settings page's check (PST.13) ---

KEY_PAGE = "https://steamcommunity.com/dev/apikey"
NO_KEY = f"Write your Steam Web API key. Make one at {KEY_PAGE}: any domain name will do."
BAD_KEY = f"A Steam Web API key is 32 letters and digits. Copy it again, whole, from {KEY_PAGE}."
KEY_REFUSED = f"Steam doesn't take this key. Make a new one at {KEY_PAGE}."
NO_PROFILE = "Write your SteamID64 (17 digits) or the custom name in your profile's address."
NO_NAME = (
    "Steam knows no profile by that name. Write the name in your profile's address"
    " (steamcommunity.com/id/…), or your SteamID64."
)
NO_ID = "Steam knows no profile with that SteamID64. Copy it again from your profile's address."
PRIVATE = (
    "Your Steam profile is private, so Steam shares nothing of it. Set My profile and Game details"
    " to Public under Privacy Settings in Steam."
)


def check(ctx):
    """The settings page's check: one part, the ``steam`` group's, from ``GetPlayerSummaries``
    (who the profile is, and whether it is public), after ``ResolveVanityURL`` for a custom name,
    each with a short timeout; a problem under the setting at fault. Asks Steam directly, never
    through a :class:`Run`, so nothing is kept. Its words never carry the key."""
    part = {"id": "steam", "title": "Steam", "ok": False}

    def wrong(says, key, message):
        return {"parts": [{**part, "says": says}], "problems": [{"key": key, "message": message}]}

    key = ctx.config.get("api_key")
    key = key.strip() if isinstance(key, str) else ""
    text = str(ctx.config.get("profile") or "").strip()
    if not key:
        return wrong("No key", "api_key", NO_KEY)
    if not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
        return wrong("The key isn't one", "api_key", BAD_KEY)
    if not text:
        return wrong("No profile", "profile", NO_PROFILE)
    try:
        steamid, name = _profile(text)
    except UnknownName:
        return wrong("Unknown profile", "profile", NO_NAME)
    try:
        if name:
            steamid = _resolved(_fetch("ISteamUser/ResolveVanityURL/v1", {"vanityurl": name},
                                       key, CHECK_TIMEOUT))  # fmt: skip
        data = _fetch("ISteamUser/GetPlayerSummaries/v2", {"steamids": steamid}, key,
                      CHECK_TIMEOUT)  # fmt: skip
    except KeyRefused:
        return wrong("It doesn't take the key", "api_key", KEY_REFUSED)
    except UnknownName:
        return wrong("Unknown profile", "profile", NO_NAME)
    except Down:
        return {"parts": [{**part, "says": "Steam isn't answering: try again in a while"}]}
    except Problem:  # a refusal nobody expected here: Steam failing, no setting at fault
        return {"parts": [{**part, "says": "Steam answers with an error: try again in a while"}]}
    players = (data.get("response") or {}).get("players") if isinstance(data, dict) else None
    me = players[0] if isinstance(players, list) and players else None
    if not isinstance(me, dict):
        return wrong("Unknown profile", "profile", NO_NAME if name else NO_ID)
    who = _text(me.get("personaname"), 80) or "your profile"
    if _int(me.get("communityvisibilitystate"), 1) != 3:
        return wrong(f"{who}: the profile is private", "profile", PRIVATE)
    return {"parts": [{**part, "ok": True, "says": f"Connected as {who}"}]}
