"""Trakt in GlueOS: four assistant tools on the owner's Trakt (``record`` marks a film or a series
as watched, ``plan`` puts one on the watchlist, ``lookup`` says what Trakt holds of a title and
``recent`` lists what was watched lately), the way back from ``record`` (``unrecord``, which core
alone calls), its titles in the ``@`` menu while the owner writes, and a title's card live in a
note, placed from the menu or left there by ``record`` and ``plan`` (their answer's ``card``). The
rules, the words and the card are ``plugins/floppy``'s; Trakt has no games. No model calls.

Trakt's contract is https://developer.trakt.tv/openapi.json (read 2026-12-24):

- ``GET /search/movie/exact?query=`` then ``GET /search/movie?query=`` is the search Trakt itself
  recommends. Only a title that equals exactly one result (after the year, when given) is read or
  recorded: anything else is said in ``done``, with the closest ones, never guessed.
- ``GET /sync/history/movies/{id}`` is every play of a film, newest first, each with its own
  ``id``. A series is read from ``GET /shows/{id}/progress/watched``: which aired episodes are
  watched. ``record`` adds the ones that are not, never one twice (Trakt keeps duplicates).
- ``POST /sync/history`` says how many plays it added and not which. ``record`` reads the history
  again and takes as its own the ids that were not there before and carry the very moment it sent.
  Unless they are exactly as many as it added, it offers no Undo rather than a wrong one.
- Trakt keeps one rating per title, apart from its plays: a whole number from 1 to 10. A half is
  left out and ``done`` says so. No call answers one title's rating or whether it is on the
  watchlist, so a run that needs one reads the whole list, once.
- A play always has a moment: without a date it is now, and ``done`` says *today*; a day before
  today is sent as its noon, in the owner's timezone.
- One write a second. A ``429`` is waited for as long as ``Retry-After`` says, up to
  ``WAIT_SECONDS`` in a run; a longer one is said. While the owner types nothing is waited for.

The sign-in is the manifest's ``oauth``: ``ctx.access_token`` gives the token and raises the words
that ask the owner to connect again. It goes to ``api.trakt.tv`` alone, never to the pictures' host.

**The settings page's check** (``{"type": "check"}``, plugin API 1.6.0): one call, ``/users/me``
signed in (its username), else the public ``/genres/movies`` (Trakt takes the client ID or not).

**Pictures.** Trakt's have to be kept, never loaded from its servers, and only for what is in use.
So the poster of a title is one of this plugin's files while a card of it is in a note (core keeps
20 files; a card past them has no picture), and the ``@`` menu shows none.

**The head of a note** (slot ``object.head``, PLG.70). A tool's run does not know its note: core
places the answer's ``card`` there after the run. So ``record`` and ``plan`` keep the title they
answered a card for (``asked``), and the block of that title drawn within ``ASKED_SECONDS`` claims
its note's head (``heads``) unless the note already has one: the same card, drawn with the block
each time. A head goes once its note no longer holds a block of its title, checked in the same
redraw; one another plugin holds is left alone, and logged.
"""

import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock

ID = "trakt"
CLASS = "trakt_record"
API = "https://api.trakt.tv"
SITE = "https://app.trakt.tv"
USER_AGENT = "Gluos"  # never anything of the owner
ONE = {"film": "movie", "series": "show"}
MANY = {"film": "movies", "series": "shows"}
KINDS = {"film": "Film", "series": "Series"}
READS = ("lookup", "recent")  # anything else changes Trakt, so it asks the gate first
UNRECORD = "unrecord"  # the way back from record, which core calls for Undo
DID = {"lookup": "found", "plan": "planned", "record": "recorded"}
RECENT_DEFAULT = 10
CANDIDATES = 5
PAGE = 250  # the most Trakt gives at once
TIMEOUT_SECONDS = 10
WRITE_GAP = 1.0
WAIT_SECONDS = 30
MAX_BYTES = 8_000_000
VIEW = "card"
MARK, ASK_RATING, RATE = "mark-done", "change-rating", "rate"
RATINGS = range(1, 11)
WHOLE = "Trakt takes whole numbers from 1 to 10"
ENTRIES = 3
LATELY = 5  # opened in the bar with no words: the most a mentions answer may hold
NONE = {"entries": []}
MENTION_SECONDS = 0.9  # two rounds inside GLUEOS_MENTIONS_TIMEOUT_SEC (2 s), which drops us
POSTERS = "posters"
POSTERS_MAX = 20  # core's own cap on the files of a plugin
POSTER_BYTES = 5_000_000
ASKED, HEADS = "asked", "heads"
ASKED_SECONDS = 3600  # a run's card reaches its note well within it: an older one was no run's
HEADS_MAX = 200  # query_records' own cap
SPECIAL = re.compile(r'([+\-!(){}\[\]^"~*?:/\\]|&&|\|\|)')  # a search reads these as operators
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")  # fmt: skip
log = logging.getLogger(f"glueos.plugins.{ID}")


class TraktError(Exception):
    """Trakt could not be reached or refused the request, or a press did not say what it was
    about; the message is in plain words."""

    for_owner = True  # they are the owner's words: the plugin page and a failed Undo show them


class ListFull(TraktError):
    """The account's own limit (420): only taking titles out helps."""


def handle(ctx, trigger, payload):
    """Every trigger: an assistant tool, the entries offered while the owner writes, the card of a
    block placed in a note, a press on one of its buttons, and the cron that keeps them true."""
    where = trigger["type"]
    if where == "check":  # settings typed or saved, under check: read only, nothing saved
        return check(ctx)
    if where == "mentions":
        return mentions(ctx, payload)
    if where == "block":
        return draw_block(ctx, payload)
    if where == "cron":
        return keep_cards(ctx)
    if where == "action":
        return pressed(ctx, trigger["id"], payload)
    return called(ctx, trigger["name"], payload)


def called(ctx, tool, payload):
    """One of the four assistant tools, or the way back from ``record`` that core alone calls."""
    if tool == UNRECORD:
        return unrecord(ctx, payload)
    if tool not in READS:
        refused = _refused(ctx, tool, payload["title"])
        if refused is not None:
            return refused
    trakt = Trakt(ctx)
    if tool == "recent":
        return recent(trakt, payload)
    kind, year = payload["kind"], payload.get("year")
    title = payload.get("catalog_title", payload["title"])
    found = _search(trakt, kind, title)
    matches = _matches(found, title, year)
    fewer = " ".join(title.split()[:-1])
    if not matches and fewer and len(found) < CANDIDATES:
        found += [r for r in _search(trakt, kind, fewer) if r not in found]
        matches = _matches(found, title, year)
    if not matches and found:
        answer = {**_closest(found, title, year, kind), DID[tool]: False}
    elif len(matches) != 1:
        answer = {"done": _unmatched(tool, payload["title"], matches), DID[tool]: False}
    else:
        answer = {"lookup": lookup, "plan": plan}.get(tool, record)(trakt, payload, matches[0])
    if tool not in READS and len(matches) != 1:
        answer["not_done"] = [k for k in ("kind", "title", "year") if k in payload]
    if tool not in READS and len(matches) == 1 and _plain(title) != _plain(payload["title"]):
        answer["done"] += f", from {payload['title']}"
    if tool not in READS and len(matches) == 1:
        params = _card_params(kind, matches[0])
        answer["card"] = {"view": VIEW, "label": params["title"][:200], "params": params}
        ctx.put_record(ASKED, {"params": params, "at": ctx.at.isoformat()},
                       record_id=f"{ID}:asked:{_file_name(params)}")  # fmt: skip
    if answer.get("planned") or answer.get("recorded"):
        _redraw(ctx, trakt)  # what the owner has placed in a note now says what Trakt holds
    return answer


class Trakt:
    """One run's requests, and what it has read of the owner's ratings and watchlist."""

    def __init__(self, ctx, patient=True):
        self._renew = ctx.access_token
        self._token = ctx.access_token()
        if self._token is None:
            raise TraktError("Trakt is not connected: press Connect on its page in Settings")
        self._client_id = ctx.config["client_id"]
        self._patient = patient  # False while the owner types: nothing is waited for or renewed
        self._waited, self._wrote = 0.0, None
        self._lists = {}
        self.zone = ctx.policy.timezone
        self.now = ctx.at.astimezone(self.zone)

    def get(self, path, **query):
        return self._call("GET", path, query)[0]

    def post(self, path, body):
        return self._call("POST", path, body=body)[0]

    def pages(self, path):
        """Every row of a list, page by page, for as many as Trakt says there are; the newest page
        alone while the owner types."""
        rows, page, last = [], 1, 1
        while page <= last:
            got, headers = self._call("GET", path, {"page": page, "limit": PAGE})
            rows += _rows(got)
            last = int(headers.get("X-Pagination-Page-Count") or 1) if self._patient else 1
            page += 1
        return rows

    def ratings(self, kind):
        """The owner's rating of each title of ``kind``, by its id."""
        return self._listed(f"/users/me/ratings/{MANY[kind]}", kind, "rating")

    def watchlist(self, kind):
        """When each title of ``kind`` went on the owner's watchlist, by its id."""
        return self._listed(f"/sync/watchlist/{MANY[kind]}/added/desc", kind, "listed_at")

    def _listed(self, path, kind, key):
        if path not in self._lists:
            self._lists[path] = {row[ONE[kind]]["ids"]["trakt"]: row.get(key)
                                 for row in self.pages(path) if _item(row, kind)}  # fmt: skip
        return self._lists[path]

    def _call(self, method, path, query=None, body=None):
        renewed = False
        while True:
            if body is not None and self._wrote is not None:
                time.sleep(max(0.0, self._wrote + WRITE_GAP - time.monotonic()))
            try:
                return self._send(method, path, query, body)
            except urllib.error.HTTPError as error:
                if error.code == 401 and self._patient and not renewed:
                    renewed, self._token = True, self._renew(renew=True)
                elif error.code == 429 and self._patient:
                    self._wait(error.headers.get("Retry-After"))
                else:
                    raise _refusal(error.code) from None
            except (urllib.error.URLError, TimeoutError, OSError):
                raise TraktError("Trakt could not be reached") from None
            finally:
                if body is not None:
                    self._wrote = time.monotonic()

    def _send(self, method, path, query, body):
        address = API + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
        headers = {"Content-Type": "application/json", "trakt-api-version": "2",
                   "trakt-api-key": self._client_id, "User-Agent": USER_AGENT,
                   "Authorization": f"Bearer {self._token}"}  # fmt: skip
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(address, data=data, headers=headers, method=method)
        timeout = TIMEOUT_SECONDS if self._patient else MENTION_SECONDS
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES)
            try:
                return json.loads(raw), response.headers
            except ValueError:
                raise TraktError("Trakt answered with something that is not JSON") from None

    def _wait(self, asked):
        """Wait what Trakt asks, or longer each time when it does not say how long."""
        seconds = float(asked) if asked and asked.isdigit() else max(2.0, 2 * self._waited)
        if self._waited + seconds > WAIT_SECONDS:
            raise TraktError(f"Trakt asks for {seconds:g} seconds before the next request")
        self._waited += seconds
        time.sleep(seconds)


def _refusal(code):
    if code == 401:
        return TraktError("Trakt refused its sign-in: press Connect again on its page in Settings")
    if code == 403:
        return TraktError("Trakt refused the client ID in this connector's settings: it deletes an"
                          " app nobody has used for 30 days")  # fmt: skip
    if code == 420:
        return ListFull("your Trakt list is full")
    if code == 429:
        return TraktError("Trakt asks to wait before the next request")
    return TraktError(f"Trakt answered {code}")


# --- the settings page's check ---

CHECK_TIMEOUT = 6  # one call, well under the 15 s the server gives a check
CHECK_PART = {"id": "trakt", "title": "Trakt"}  # the id of the page's group
NO_CLIENT = "Paste the Client ID of the app you made in Trakt, in Settings, Apps."
CLIENT_REFUSED = (
    "Trakt does not take this Client ID: it deletes an app nobody used for 30 days. Make another"
    " at https://app.trakt.tv/settings/apps/api/new and paste its Client ID."
)


def check(ctx):
    """The settings page's check: one part, the page's Trakt group, from one cheap call with a
    short timeout. Signed in, ``/users/me`` names the account; not yet, a public list says whether
    Trakt takes the client ID. Its words never carry the client ID or a token."""
    client_id = str(ctx.config.get("client_id") or "").strip()
    if not client_id:
        return _checked(False, "No Client ID", {"key": "client_id", "message": NO_CLIENT})
    try:
        token = ctx.access_token()
    except Exception as error:  # the sign-in ended or could not be renewed: the owner's words
        if getattr(type(error), "for_owner", False) is not True:
            raise
        return _checked(False, " ".join(str(error).split())[:200] or "Connect Trakt again")
    try:
        answer = _check_call(client_id, token, "/users/me" if token else "/genres/movies")
    except urllib.error.HTTPError as error:
        if error.code == 403:
            return _checked(False, "It does not take the Client ID",
                            {"key": "client_id", "message": CLIENT_REFUSED})  # fmt: skip
        if error.code == 401 and token:
            return _checked(False, "Trakt ended the sign-in: press Connect again")
        return _checked(False, "Trakt answers with an error: try again in a while")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return _checked(False, "Trakt does not answer: try again in a while")
    if not token:
        return _checked(False, "Connect your Trakt account")
    user = answer.get("username") if isinstance(answer, dict) else None
    if isinstance(user, str) and user.strip():
        return _checked(True, f"Connected as {' '.join(user.split())[:80]}")
    return _checked(True, "Connected")


def _checked(ok, says, problem=None):
    return {"parts": [{**CHECK_PART, "ok": ok, "says": says}],
            "problems": [problem] if problem else []}  # fmt: skip


def _check_call(client_id, token, path):
    """One GET of Trakt's API for the check, its JSON; raises what ``urlopen`` raises."""
    headers = {"Content-Type": "application/json", "trakt-api-version": "2",
               "trakt-api-key": client_id, "User-Agent": USER_AGENT}  # fmt: skip
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(API + path, headers=headers)
    with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT) as response:
        return json.loads(response.read(MAX_BYTES))


# --- while the owner writes ---


def mentions(ctx, payload):
    """``{entries}`` for the words the owner is typing: up to three of Trakt's titles, each with
    what Trakt holds of it, the card to place, and, on the first one that is not watched, what the
    owner may do with it from the menu. No words (opened in the bar): what was watched last, drawn
    the same way. Nothing is offered while Trakt is not connected."""
    words = payload["q"].strip()
    if not words:
        try:  # opened in the bar with no words: quiet whatever happens, never the owner's problem
            return _entries(Trakt(ctx, patient=False), _lately) if _connected(ctx) else NONE
        except Exception:
            return NONE
    if not _connected(ctx):
        return NONE
    trakt = Trakt(ctx, patient=False)
    found = _ranked(_found(trakt, "/search/movie,show", SPECIAL.sub(r"\\\1", words)), words)
    return _entries(trakt, lambda _: found[:ENTRIES])


def _entries(trakt, finding):
    """The menu's entries for the titles ``finding(trakt)`` gives, each with what Trakt holds of
    it, the card to place and, on the first one that is not watched, what the owner may do."""
    found = finding(trakt)
    entries, offered = [], False
    for (kind, item), held in zip(found, _all_held(trakt, found), strict=True):
        params = _card_params(kind, item)
        entry = {
            "id": f"{kind}:{params['id']}",
            "title": item["title"],
            "subtitle": " · ".join([*_about(params), _state_words(held, trakt)]),
            "place": {"label": "Place its card", "view": VIEW, "params": params},
        }
        if not offered and held["status"] != "completed":
            entry["actions"], offered = _offered(held, params), True
        entries.append(entry)
    return {"entries": entries}


def _lately(trakt):
    """What was watched last, newest first, up to ``LATELY`` titles (a series once, by its last
    episode watched): both histories in one round."""

    def read(kind):
        path = f"/users/me/history/{MANY[kind]}"
        plays = _rows(trakt.get(path, page=1, limit=LATELY if kind == "film" else PAGE))
        return [(_when(play.get("watched_at")), kind, item) for play in plays
                if (item := _item(play, kind)) is not None]  # fmt: skip

    with ThreadPoolExecutor(max_workers=len(ONE)) as pool:
        rows = [row for listed in pool.map(read, ONE) for row in listed]
    found, seen = [], set()
    for _, kind, item in sorted(rows, key=lambda row: row[0], reverse=True):
        if (kind, _trakt_id(item)) not in seen:
            seen.add((kind, _trakt_id(item)))
            found.append((kind, item))
    return found[:LATELY]


def _ranked(found, words):
    """A title called exactly that, then one starting with the words, in Trakt's own order."""
    plain = _plain(words)
    rank = lambda item: (_plain(item[1]["title"]) != plain,  # noqa: E731
                         not _plain(item[1]["title"]).startswith(plain))  # fmt: skip
    return sorted(found, key=rank)


def _all_held(trakt, found):
    """What Trakt holds of each title, asked for together: one round of requests."""
    if not found:
        return []
    kinds = {kind for kind, _ in found}
    with ThreadPoolExecutor(max_workers=len(found) + 2 * len(kinds)) as pool:
        lists = [pool.submit(read, kind) for kind in kinds
                 for read in (trakt.ratings, trakt.watchlist)]  # fmt: skip
        watched = [pool.submit(_watched, trakt, kind, _trakt_id(item)) for kind, item in found]
        for listed in lists:
            listed.result()
        return [_held(trakt, kind, _trakt_id(item), seen.result())
                for (kind, item), seen in zip(found, watched, strict=True)]  # fmt: skip


def _offered(held, params):
    """What the owner may do from the menu with the first title that is not watched."""
    offered = []
    if held["status"] == "none":
        offered.append({"action": "plan", "label": "Plan to watch", "icon": "bookmark",
                        "says": "and put {entry} on your list", "input": params})  # fmt: skip
    offered.append({"action": "record", "label": "Mark watched", "detail": "Today",
                    "icon": "check-circle", "says": "and mark {entry} watched",
                    "input": params})  # fmt: skip
    return offered


def _card_params(kind, item):
    """What a card is drawn from and what a press acts on: Trakt's own entry, the one the owner
    picked, so nothing is ever looked up again from words."""
    params = {"kind": kind, "id": _trakt_id(item), "slug": item["ids"]["slug"],
              "title": item["title"]}  # fmt: skip
    return {**params, "year": item["year"]} if isinstance(item.get("year"), int) else params


# --- what the owner presses ---


def pressed(ctx, action, payload):
    """A press: on an entry of the ``@`` menu, or on one of a card's own buttons."""
    if action in ("plan", "record"):  # the entry's own input says which title
        return _act(ctx, action, _asked(payload.get("input")))
    block = _placed(ctx, payload.get("block"))
    if block is None:
        return {"done": "That film card is no longer in the note"}
    params = block["params"]
    if action == ASK_RATING:
        _draw(ctx, Trakt(ctx), block, _posters(ctx), asking=True)
        return {"done": f"Asked what you give {params['title']}"}
    if action == RATE and payload.get("rating") not in RATINGS:
        raise TraktError("A rating is one of the ten numbers on the card")
    return _act(ctx, action, params, payload.get("rating"))


def _act(ctx, action, params, rating=None):
    """``plan``, ``record`` (today) or a new ``rate`` on the title the press named, and then every
    card this plugin has placed drawn again from what Trakt holds now."""
    refused = _refused(ctx, action, params["title"])
    trakt = Trakt(ctx)
    if refused is not None:
        _redraw(ctx, trakt)  # so a card that was asking for a rating stops asking
        return refused
    match = {"title": params["title"], "ids": {"trakt": params["id"], "slug": params["slug"]},
             "year": params.get("year")}  # fmt: skip
    asked = {"kind": params["kind"], "title": params["title"]}
    if action == "plan":
        answer = plan(trakt, asked, match)
    elif action == RATE:
        answer = _rate(trakt, params["kind"], match, rating, replace=True)
    else:
        answer = record(trakt, asked, match)
    _redraw(ctx, trakt)
    return answer


def _asked(given):
    """The entry's own input, as it comes back from a client: the title it named, or nothing."""
    given = given if isinstance(given, dict) else {}
    words = [given.get(key) for key in ("slug", "title")]
    named = all(isinstance(word, str) and word for word in words)
    if given.get("kind") not in ONE or type(given.get("id")) is not int or not named:
        raise TraktError("That entry does not say which title it is about")
    params = {key: given[key] for key in ("kind", "id", "slug", "title")}
    return {**params, "year": given["year"]} if isinstance(given.get("year"), int) else params


# --- the card ---


def draw_block(ctx, payload):
    """The ``block`` trigger: the card of a block just placed in a note, or asked to draw again."""
    if not _connected(ctx):
        return {"done": "Trakt is not connected"}
    block = {key: payload[key] for key in ("object_id", "block_id", "params")}
    heads = _heads(ctx)
    if _was_asked(ctx, block["params"]) and block["object_id"] not in heads:
        heads[block["object_id"]] = ctx.put_record(
            HEADS, {"object_id": block["object_id"], "params": block["params"]},
            target_object_id=block["object_id"], record_id=f"{ID}:head:{block['object_id']}",
        )  # fmt: skip
    _draw(ctx, Trakt(ctx), block, _tidy_posters(ctx), heads)
    return {"done": f"Drew the card of {payload['params']['title']}"}


def keep_cards(ctx):
    """The cron, every six hours: a change made in Trakt itself reaches the cards in notes."""
    if not ctx.blocks(VIEW):
        _tidy_posters(ctx)
        _drop_heads(ctx, [], _heads(ctx))
        return None
    if not _connected(ctx):
        return {"done": "Trakt is not connected"}
    drew, kept = _redraw(ctx, Trakt(ctx))
    said = "one film card" if drew == 1 else f"{drew} film cards"
    return {"done": f"Drew {said} again", "drew": drew, "kept": kept}


def _redraw(ctx, trakt):
    """Every card this plugin has placed, drawn again. One that Trakt cannot answer for keeps the
    drawing it has rather than failing what has already been done."""
    placed, heads = ctx.blocks(VIEW), _heads(ctx)
    _drop_heads(ctx, placed, heads)
    if not placed:
        return 0, 0
    posters, drew = _tidy_posters(ctx), 0
    for block in placed:
        try:
            _draw(ctx, trakt, block, posters, heads)
            drew += 1
        except TraktError:
            pass
    return drew, len(placed) - drew


def _draw(ctx, trakt, block, posters, heads=None, asking=False):
    """One placed block, filled with the card of what Trakt holds of its title now, and its
    note's head with the same card when the head holds that title."""
    params, object_id = block["params"], block["object_id"]
    held = _held(trakt, params["kind"], params["id"], _watched(trakt, params["kind"], params["id"]))
    drawn = _card(params, held, trakt, block["block_id"], asking,
                  _poster(ctx, trakt, params, posters))  # fmt: skip
    ctx.publish_surface(
        "object.block",
        drawn,
        surface_id=f"plugin:{ID}:object.block:{block['block_id']}",
        target_object_id=object_id,
    )
    heads = _heads(ctx) if heads is None else heads
    head = heads.get(object_id)
    if head is None or _file_name(head.data["params"]) != _file_name(params):
        return
    try:
        ctx.publish_surface("object.head", drawn, surface_id=_head_id(object_id),
                            target_object_id=object_id)  # fmt: skip
    except ctx.HeadTaken as taken:  # the first to publish keeps the place
        log.info("left the head of a note alone: %s", taken)
        ctx.delete_record(HEADS, head.id)
        del heads[object_id]


def _heads(ctx):
    """The notes whose head this plugin holds, each with the record of the title it shows."""
    return {row.data["object_id"]: row for row in ctx.query_records(HEADS, limit=HEADS_MAX)}


def _drop_heads(ctx, placed, heads):
    """Take down each head whose note no longer holds a block of its title."""
    named = {(b["object_id"], _file_name(b["params"])) for b in placed}
    for object_id, head in list(heads.items()):
        if (object_id, _file_name(head.data["params"])) not in named:
            ctx.remove_surface(_head_id(object_id))
            ctx.delete_record(HEADS, head.id)
            del heads[object_id]


def _was_asked(ctx, params):
    """Whether a ``record`` or ``plan`` answered a card of this title lately; the ask is used up,
    and those of runs whose card never reached a note are dropped."""
    asked, key = False, f"{ID}:asked:{_file_name(params)}"
    for row in ctx.query_records(ASKED, limit=HEADS_MAX):
        fresh = ctx.at - datetime.fromisoformat(row.data["at"]) < timedelta(seconds=ASKED_SECONDS)
        if row.id == key:
            asked = fresh
        if row.id == key or not fresh:
            ctx.delete_record(ASKED, row.id)
    return asked


def _head_id(object_id):
    return f"plugin:{ID}:object.head:{object_id}"


def _card(params, held, trakt, block_id, asking, picture):
    """The drawing, from ``schemas/catalog.json`` alone: the poster, the title, ``kind · year``,
    the line of what Trakt holds and the one press the card offers. Trakt's own name beside it is
    the client's chrome, so the card draws no attribution of its own."""
    press, done = {"block": block_id}, held["status"] == "completed"
    sign = {"completed": "check-circle", "planned": "bookmark"}.get(held["status"], "film")
    below = _ratings(press) if asking else _buttons(params, done, press)
    poster = [] if picture is None else [
        {"id": "poster", "component": "Image", "url": picture, "variant": "poster",
         "fit": "contain", "description": params["title"]},
    ]  # fmt: skip
    return [
        {"id": "root", "component": "Row", "children": [c["id"] for c in poster] + ["info"],
         "align": "start", "gap": "medium"},
        *poster,
        {"id": "info", "component": "Column", "children": ["head", "state", below[0]["id"]],
         "gap": "small", "weight": 4},
        {"id": "head", "component": "Column", "children": ["title", "about"], "gap": "tight"},
        {"id": "title", "component": "Text", "variant": "title", "text": params["title"]},
        {"id": "about", "component": "Text", "variant": "caption",
         "text": " · ".join(_about(params))},
        {"id": "state", "component": "Row", "children": ["sign", "holds"], "gap": "tight",
         "align": "center"},
        {"id": "sign", "component": "Icon", "name": sign, **({"tone": "done"} if done else {})},
        {"id": "holds", "component": "Text", "text": _state_words(held, trakt, bold=True)},
        *below,
    ]  # fmt: skip


def _buttons(params, done, press):
    """The card's one press, and the title's own page in Trakt beside it."""
    event = {"event": {"name": f"{ID}.{ASK_RATING if done else MARK}", "context": press}}
    button = {"id": "act", "component": "Button", "child": "act_label", "action": event}
    if not done:  # the one filled button of the card (UI_GUIDELINES.md 2.9)
        button["variant"] = "primary"
    page = f"{SITE}/{MANY[params['kind']]}/{urllib.parse.quote(params['slug'], safe='')}"
    return [
        {"id": "acts", "component": "Row", "children": ["act", "open"], "gap": "small",
         "align": "center"},
        button,
        {"id": "act_label", "component": "Text", "text": "Change rating" if done
         else "Mark watched"},
        {"id": "open", "component": "Button", "variant": "borderless", "child": "open_label",
         "address": page},
        {"id": "open_label", "component": "Text", "text": "Open in Trakt"},
    ]  # fmt: skip


def _ratings(press):
    """*Change rating*, pressed: the ten numbers, as the card asks for one."""
    drawn = [
        {"id": "acts", "component": "Column", "gap": "tight", "children": ["rate_label", "rates"]},
        {"id": "rate_label", "component": "Text", "variant": "caption", "text": "Rate it"},
        {"id": "rates", "component": "Row", "gap": "small", "align": "center",
         "children": [f"r{n}" for n in RATINGS]},
    ]  # fmt: skip
    for number in RATINGS:
        event = {"event": {"name": f"{ID}.{RATE}", "context": {**press, "rating": number}}}
        drawn.append({"id": f"r{number}", "component": "Button", "child": f"r{number}_label",
                      "action": event})  # fmt: skip
        drawn.append({"id": f"r{number}_label", "component": "Text", "text": str(number)})
    return drawn


def _placed(ctx, block_id):
    """The card the press came from, among the ones this plugin has placed; ``None`` once the
    owner has taken it out of the note."""
    return next((b for b in ctx.blocks(VIEW) if b["block_id"] == block_id), None)


def _posters(ctx):
    """The pictures kept so far: the file name and the address each is served at."""
    kept = ctx.query_records(POSTERS, limit=POSTERS_MAX)
    return {row.data["name"]: row.data["path"] for row in kept}


def _tidy_posters(ctx):
    """The pictures still kept, once those of titles no card shows any more are gone."""
    shown = {_file_name(b["params"]) for b in ctx.blocks(VIEW)}
    kept = _posters(ctx)
    for name in set(kept) - shown:
        ctx.delete_file(name)
        ctx.delete_record(POSTERS, f"{ID}:{name}")
        del kept[name]
    return kept


def _poster(ctx, trakt, params, posters):
    """Where the title's picture is served from, fetched the first time; ``None`` without one."""
    name = _file_name(params)
    if name in posters or len(posters) >= POSTERS_MAX:
        return posters.get(name)
    try:
        about = trakt.get(f"/{MANY[params['kind']]}/{params['id']}", extended="full")
        data = _picture(about["images"]["poster"][0])
    except (TraktError, KeyError, IndexError, TypeError):
        return None
    if data is None:
        return None
    posters[name] = ctx.put_file(name, data, "image/webp")
    ctx.put_record(POSTERS, {"name": name, "path": posters[name]}, record_id=f"{ID}:{name}")
    return posters[name]


def _picture(address):
    """The bytes of one of Trakt's pictures (``host/path``, always WebP). The host gets neither the
    owner's token nor the client id, and a picture that cannot be had is no reason to fail."""
    address = "https://" + address.removeprefix("https://")
    if not (urllib.parse.urlsplit(address).hostname or "").endswith(".trakt.tv"):
        return None
    request = urllib.request.Request(address, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = response.read(POSTER_BYTES + 1)
    except OSError:
        return None
    webp = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return data if webp and len(data) <= POSTER_BYTES else None


def _file_name(params):
    return f"{params['kind']}-{params['id']}"


# --- what Trakt holds of a title ---


def _watched(trakt, kind, trakt_id):
    """A film's plays, newest first, or a series' watched progress."""
    if kind == "film":
        return _plays(trakt, kind, trakt_id)
    progress = trakt.get(f"/shows/{trakt_id}/progress/watched")
    if not isinstance(progress, dict):
        raise TraktError("Trakt answered a series' progress with something unexpected")
    return progress


def _held(trakt, kind, trakt_id, watched):
    """What Trakt holds of a title: its ``status`` (completed, in progress, planned or none), the
    ``day`` it was last watched or put on the list, its ``rating``, how many ``times`` a film was
    watched, and the episodes of a series."""
    held = {"status": "none", "day": None, "rating": trakt.ratings(kind).get(trakt_id)}
    if kind == "film" and watched:
        return {**held, "status": "completed", "day": _day(watched[0].get("watched_at"), trakt),
                "times": len(watched)}  # fmt: skip
    if kind == "series" and watched.get("completed"):
        seen, aired = watched["completed"], watched.get("aired") or 0
        return {**held, "status": "completed" if seen >= aired else "in progress",
                "day": _day(watched.get("last_watched_at"), trakt),
                "episodes": f"{seen} of {aired} episodes"}  # fmt: skip
    if trakt_id in trakt.watchlist(kind):
        return {**held, "status": "planned", "day": _day(trakt.watchlist(kind)[trakt_id], trakt)}
    return held


def _state_words(held, trakt, bold=False):
    """What Trakt holds, in the owner's words, as the menu and the card's own line say it."""
    on = _said_day(held["day"], trakt) if held["day"] else None
    said = {
        "completed": f"Watched {on}" if on else "Watched",
        "in progress": f"In progress · {held.get('episodes')}",
        "planned": f"On your list since {on}" if on else "On your list",
        "none": "Not in your Trakt" if held["rating"] is None else "Not marked as watched",
    }[held["status"]]
    if held["rating"] is None:
        return said
    return f"{said} · **{held['rating']} / 10**" if bold else f"{said} · {held['rating']} / 10"


def _about(params):
    return [KINDS[params["kind"]], *([str(params["year"])] if "year" in params else [])]


# --- the tools ---


def record(trakt, payload, match):
    """``{done, recorded}``, with ``undo`` when Trakt told which plays it added."""
    kind, trakt_id, day = payload["kind"], _trakt_id(match), payload.get("date")
    rating, left_out = _whole(payload.get("rating"))
    watched, today = _watched(trakt, kind, trakt_id), trakt.now.date().isoformat()
    missing = _missing(watched) if kind == "series" else []
    if kind == "series" and not watched.get("aired"):
        return {"done": f"Didn't record {_named(match)} in Trakt: no episode of it has aired",
                "recorded": False}  # fmt: skip
    if kind == "film":
        days = [_day(play.get("watched_at"), trakt) for play in watched]
        # an undated play may be this same viewing; a day no play is from is a rewatch
        already = bool(days) and (day is None or None in days or day in days)
        on = None if None in days else day or (days[0] if days else None)
    else:
        # a series is watched once: each episode already in the history would be added again
        already, on = not missing, _day(watched.get("last_watched_at"), trakt)
    if already:
        return _rate(trakt, kind, match, rating, payload.get("replace_rating"), left_out, on)
    at = _moment(trakt, day)
    entry = {"ids": {"trakt": trakt_id}}
    if kind == "film":
        entry["watched_at"] = at
    else:
        entry["seasons"] = [{"number": season, "episodes": [{"number": n, "watched_at": at}
                                                            for n in episodes]}
                            for season, episodes in missing]  # fmt: skip
    if kind == "series":
        watched = _plays(trakt, kind, trakt_id) if watched["completed"] else []
    before = {play["id"] for play in watched}
    listed = trakt_id in trakt.watchlist(kind)
    count = 1 if kind == "film" else sum(len(episodes) for _, episodes in missing)
    answer = trakt.post("/sync/history", {MANY[kind]: [entry]})
    added = answer.get("added") if isinstance(answer, dict) else None
    if not (added or {}).get("movies" if kind == "film" else "episodes"):
        raise TraktError(f"Trakt did not take {_named(match)} as watched")
    said = "today" if day in (None, today) else f"on {_said_day(day, trakt)}"
    done = f"Marked {_named(match)} as watched {said} in Trakt"
    undo = {}
    try:
        after = [p for p in _plays(trakt, kind, trakt_id) if p["id"] not in before]
        new = [play["id"] for play in after if _when(play.get("watched_at")) == _when(at)]
        if len(new) == count:
            undo = {"entries": new, **({"listed": True} if listed else {})}
        if rating is not None:
            rated = _rate(trakt, kind, match, rating, payload.get("replace_rating"))
            if rated["recorded"] and undo:
                undo["rating"] = rated["undo"]["args"]["rating"]
            elif not rated["recorded"] and trakt.ratings(kind)[trakt_id] != rating:
                done += f", which keeps its rating of {trakt.ratings(kind)[trakt_id]}"
    except TraktError as error:  # the play is there: say so, and what is missing beside it
        done += f", but not its rating: {error}" if rating is not None else ""
    answer = {"done": done + left_out, "recorded": True}
    return {**answer, "undo": _way_back(kind, match, undo)} if undo else answer


def _rate(trakt, kind, match, rating, replace=False, left_out="", on=None):
    """``{done, recorded}`` for a title Trakt already holds as watched: a rating is added when it
    has none, replaced only with ``replace``."""
    trakt_id = _trakt_id(match)
    held = trakt.ratings(kind).get(trakt_id)
    if rating is not None and rating != held and (held is None or replace):
        trakt.post("/sync/ratings", {MANY[kind]: [{"ids": {"trakt": trakt_id}, "rating": rating}]})
        trakt.ratings(kind)[trakt_id] = rating
        said = (f"Added your rating of {rating} to {_named(match)}" if held is None
                else f"Changed your rating of {_named(match)} from {held} to {rating}")  # fmt: skip
        return {"done": f"{said} in Trakt", "recorded": True,
                "undo": _way_back(kind, match, {"rating": held})}  # fmt: skip
    dated = f" on {on}" if on else ""
    kept = f" and keeps its rating of {held}" if rating not in (None, held) else ""
    return {"done": f"{_named(match)} was already marked as watched in Trakt{dated}{kept}"
                    f"{left_out}", "recorded": False}  # fmt: skip


def _whole(rating):
    """The rating Trakt can hold, and what to say of one it cannot: never rounded."""
    if rating is None or rating in RATINGS:
        return (None if rating is None else int(rating)), ""
    return None, f" (your rating of {rating:g} was left out: {WHOLE})"


def _way_back(kind, match, changed):
    """The ``undo`` a ``record`` answer carries: the plays it added (``entries``), the rating it
    replaced (``None``: there was none) and whether the title was on the watchlist."""
    args = {"kind": kind, "id": _trakt_id(match), "title": _named(match), **changed}
    return {"tool": UNRECORD, "args": args}


def unrecord(ctx, payload):
    """Take the owner's ``record`` back, on what it changed and nothing else. Raises when Autonomy
    does not allow a write to Trakt, so the note says it was not taken back and keeps its Undo."""
    verdict = ctx.gate(CLASS).verdict
    if verdict != "allow":
        raise TraktError(f"Trakt record {_why(verdict)} in Autonomy")
    trakt, kind = Trakt(ctx), payload["kind"]
    item = {"ids": {"trakt": payload["id"]}}
    if "entries" in payload:
        trakt.post("/sync/history/remove", {"ids": payload["entries"]})
    if "rating" in payload and payload["rating"] is None:
        trakt.post("/sync/ratings/remove", {MANY[kind]: [item]})
    elif "rating" in payload:
        trakt.post("/sync/ratings", {MANY[kind]: [{**item, "rating": payload["rating"]}]})
    if payload.get("listed"):  # Trakt may take a watched title off the list; one still on it stays
        trakt.post("/sync/watchlist", {MANY[kind]: [item]})
    _redraw(ctx, trakt)
    if "entries" in payload:
        return {"done": f"Took {payload['title']} back out of your Trakt"}
    return {"done": f"Put {payload['title']} back as it was in your Trakt"}


def plan(trakt, payload, match):
    """``{done, planned}``: the title on the owner's watchlist, unless Trakt already holds it as
    planned, in progress or watched."""
    kind, trakt_id = payload["kind"], _trakt_id(match)
    held = _held(trakt, kind, trakt_id, _watched(trakt, kind, trakt_id))
    already = {"completed": "already marked as watched", "in progress": "already in progress",
               "planned": "already on your list"}.get(held["status"])  # fmt: skip
    if already:
        return {"done": f"{_named(match)} is {already} in Trakt", "planned": False}
    try:
        trakt.post("/sync/watchlist", {MANY[kind]: [{"ids": {"trakt": trakt_id}}]})
    except ListFull as full:
        return {"done": f"Didn't add {_named(match)}: {full}", "planned": False}
    trakt.watchlist(kind)[trakt_id] = trakt.now.isoformat()
    return {"done": f"Added {_named(match)} to your Trakt list of what to watch", "planned": True}


def lookup(trakt, payload, match):
    """``{done, found, in_history}`` and what Trakt holds of the title: ``status``, ``rating``,
    ``finished`` (the last day it was watched), ``times`` and ``episodes``."""
    kind, trakt_id = payload["kind"], _trakt_id(match)
    held = _held(trakt, kind, trakt_id, _watched(trakt, kind, trakt_id))
    status, day, times = held["status"], held["day"], held.get("times", 1)
    rated = "" if held["rating"] is None else f", rated {held['rating']}"
    answer = {"found": True, "in_history": status in ("completed", "in progress"),
              "title": match["title"], "year": match.get("year"), "status": status,
              "rating": held["rating"], "episodes": held.get("episodes"),
              "finished": day if status == "completed" else None,
              "times": times if status == "completed" and kind == "film" else None}  # fmt: skip
    if status == "none":
        said = f"{_named(match)} is not in your Trakt history{rated}"
    elif status == "planned":
        since = f" since {day}" if day else ""
        said = f"{_named(match)} is on your Trakt list of what to watch{since}{rated}"
    else:
        what = "watched" if status == "completed" else f"in progress, {held['episodes']}"
        what += f" {times} times" if times > 1 else ""
        dated = "" if not day else f" on {day}" if what == "watched" else f", last on {day}"
        said = f"{_named(match)} is in Trakt: {what}{dated}{rated}"
    return {"done": said, **{key: value for key, value in answer.items() if value is not None}}


def recent(trakt, payload):
    """``{done, items}``: what was watched last, newest first; a series counts once, by the last
    episode of it that was watched."""
    limit, since = payload.get("limit", RECENT_DEFAULT), payload.get("since")
    asked = {} if since is None else {"start_at": _utc(_local(trakt, since, clock()))}
    rows = []
    for kind in [payload["kind"]] if "kind" in payload else list(ONE):
        path, seen = f"/users/me/history/{MANY[kind]}", set()
        for play in _rows(trakt.get(path, page=1, limit=limit if kind == "film" else PAGE,
                                    **asked)):  # fmt: skip
            item = _item(play, kind)
            if item is None or (kind == "series" and _trakt_id(item) in seen):
                continue
            seen.add(_trakt_id(item))
            rows.append((_when(play.get("watched_at")), kind, item, play))
    rows = sorted(rows, key=lambda row: row[0], reverse=True)[:limit]
    items = []
    for _, kind, item, play in rows:
        episode = play.get("episode") if kind == "series" else None
        told = {"kind": kind, "title": item["title"], "year": item.get("year"),
                "episode": f"S{episode['season']} E{episode['number']}" if episode else None,
                "date": _day(play.get("watched_at"), trakt),
                "rating": trakt.ratings(kind).get(_trakt_id(item))}  # fmt: skip
        items.append({key: value for key, value in told.items() if value is not None})
    after = f" since {since}" if since else ""
    if not items:
        return {"done": f"Trakt holds nothing watched{after}", "items": []}
    count = "one" if len(items) == 1 else len(items)
    return {"done": f"Read the last {count} watched in Trakt{after}", "items": items}


def _refused(ctx, doing, title):
    """``None`` while Autonomy allows a write to Trakt, else the answer that says it did not."""
    verdict = ctx.gate(CLASS).verdict
    if verdict == "allow":
        return None
    said = f"Trakt record {_why(verdict)} in Autonomy"
    if doing == "plan":
        return {"done": f"Didn't add {title} to your Trakt list: {said}", "planned": False}
    return {"done": f"Didn't record {title} in Trakt: {said}", "recorded": False}


def _why(verdict):
    return "is turned off" if verdict == "deny" else "asks first"


def _connected(ctx):
    return ctx.access_token() is not None


def _plays(trakt, kind, trakt_id):
    """Every play of a film, or of each episode of a series, with its own id."""
    return [play for play in trakt.pages(f"/sync/history/{MANY[kind]}/{trakt_id}")
            if isinstance(play.get("id"), int)]  # fmt: skip


def _missing(progress):
    """``[(season, [episode])]``: what has aired of a series and is not watched."""
    left = [(season["number"], [e["number"] for e in season["episodes"] if not e["completed"]])
            for season in progress.get("seasons") or []]  # fmt: skip
    return [(season, episodes) for season, episodes in left if episodes]


# --- titles and days ---


def _search(trakt, kind, title):
    """Trakt's own order: the titles called that, then the rest, each once."""
    exact = _found(trakt, f"/search/{ONE[kind]}/exact", title)
    broad = _found(trakt, f"/search/{ONE[kind]}", SPECIAL.sub(r"\\\1", title))
    return list({_trakt_id(item): item for _, item in exact + broad}.values())


def _found(trakt, path, words):
    kinds = {one: kind for kind, one in ONE.items()}
    rows = _rows(trakt.get(path, query=words, page=1, limit=20))
    return [(kinds[row["type"]], row[row["type"]]) for row in rows
            if row.get("type") in kinds and _item(row, kinds[row["type"]])]  # fmt: skip


def _rows(answer):
    if not isinstance(answer, list):
        raise TraktError("Trakt answered a list with something unexpected")
    return [row for row in answer if isinstance(row, dict)]


def _item(row, kind):
    """The film or series of a row, when it has the title and the ids everything here needs."""
    item = row.get(ONE[kind])
    ids = item.get("ids") if isinstance(item, dict) else None
    if not isinstance(ids, dict) or not isinstance(ids.get("trakt"), int):
        return None
    return item if isinstance(ids.get("slug"), str) and isinstance(item.get("title"), str) else None


def _trakt_id(item):
    return item["ids"]["trakt"]


def _closest(found, title, year, kind):
    """``{done, candidates}``: the first results in Trakt's own order, those of ``year`` ahead."""
    near = sorted(found, key=lambda r: year is not None and r.get("year") != year)[:CANDIDATES]
    named = ", ".join(_named(r) for r in near[:3])
    are = "closest is" if len(near) == 1 else "closest are"
    asked = _named({"title": title, "year": year})
    return {
        "done": f"Nothing in Trakt is called {asked}: the {are} {named}",
        "candidates": [
            {"title": r["title"], "kind": kind}
            | ({"year": r["year"]} if isinstance(r.get("year"), int) else {})
            for r in near
        ],
    }


def _matches(found, title, year):
    exact = [r for r in found if _plain(r["title"]) == _plain(title)]
    return exact if year is None else [r for r in exact if r.get("year") == year]


def _unmatched(tool, title, matches):
    did = {"lookup": f"Couldn't look {title} up in Trakt",
           "plan": f"Didn't add {title} to your Trakt list"}.get(
               tool, f"Didn't record {title} in Trakt")  # fmt: skip
    if not matches:
        return f"{did}: no title there matches it"
    named = ", ".join(_named(m) for m in matches[:3])
    return f"{did}: several titles match ({named}); a year would tell"


def _named(item):
    year = item.get("year")
    return f"{item['title']} ({year})" if isinstance(year, int) else item["title"]


def _plain(text):
    folded = unicodedata.normalize("NFKD", text).casefold()
    kept = "".join(c for c in folded if c.isalnum() or c.isspace())
    return " ".join(kept.split())


def _when(value):
    """Trakt's date-time, to the second, or the first moment there is."""
    try:
        return datetime.fromisoformat(value).astimezone(UTC).replace(microsecond=0)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)


def _day(value, trakt):
    """The day of a moment where the owner is. ``None`` without one, or for the first of 1970: a
    play marked *watched, no date* has none, and Trakt does not say how it answers it."""
    moment = _when(value)
    return moment.astimezone(trakt.zone).date().isoformat() if moment.timestamp() > 86400 else None


def _said_day(day, trakt):
    """A day in the owner's words: *today*, *14 Nov* this year, *3 Mar 2024* before it."""
    on, today = date.fromisoformat(day), trakt.now.date()
    if on == today:
        return "today"
    said = f"{on.day} {MONTHS[on.month - 1]}"
    return said if on.year == today.year else f"{said} {on.year}"


def _local(trakt, day, at):
    return datetime.combine(date.fromisoformat(day), at, trakt.zone)


def _moment(trakt, day):
    """When a play is said to have been: now, or the noon of a day before today."""
    today = day in (None, trakt.now.date().isoformat())
    return _utc(trakt.now if today else _local(trakt, day, clock(12)))


def _utc(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
