"""Hacker News, Lobsters, subreddits and any RSS or Atom feed, as one card of tabs on Home. No
model calls.

Settings: ``card1_name`` and ``sources``, a list of up to :data:`SOURCES`, one tab each, in its
order: ``{"source": <text>, "name": <optional>}``. A source's text is ``hn`` (the Hacker News front
page) or a web address; ``lobsters`` is the Lobsters front page, ``lobsters:rust`` one of its tags.
``r/python`` is a subreddit (hot); ``r/python new``, ``r/python top day`` and ``r/python top week``
are its other lists (``top`` alone is ``top day``). ``name`` is what its tab says; an address may
also carry it before it (``Dev blog https://example.com/feed.xml``). A card needs two or more
sources to show tabs; with one it is a plain list. A blank row is skipped and a source written
twice is one tab, the first.

Until PLX.10 the sources were 20 numbered settings (``card1_source1`` ... ``source20``), before
that three cards of six; the manifest's ``config_moves`` turns them into the list, in order, when
the new manifest is installed or an older Blueprint comes in. The ``card1_*`` settings keep the
names they had. The first run after an upgrade from three cards retires the surfaces of cards 2 and
3 (:func:`_retire_old_cards`), once.

Reddit is read the way its API allows a server to: an app the owner registers once (settings
``reddit_app_name``, ``reddit_client_id`` and the write-only ``reddit_client_secret``). A token
comes from ``/api/v1/access_token`` (client-credentials grant, HTTP basic with the id and secret)
and is kept in the ``token`` record until it expires: handlers load afresh on every run, so a
module-level cache would be gone before the next one, and the token (read-only, a day at most,
the app's own) is harmless in a record where the secret would not be. A listing that answers 401
or 403 gets one new token and one more try; then the tab says Reddit is not answering and keeps
its rows. The secret only ever leaves in the one ``Authorization`` header of the token request,
which is never redirected; no error, step, record or card carries it. The plugin sends its own
name (``<app name>/1.0``) and never imitates a browser.

A card set to show pictures (``card1_pictures``) puts on each row the picture address its
source itself gives for that item: Reddit's ``thumbnail``, a feed's ``media:thumbnail``, an
image ``media:content`` or ``enclosure`` (Hacker News and Lobsters give none). Only an ``https``
address goes on the row; the browser loads it from the source's own servers, lazily and without a
referrer. Nothing is downloaded, resized or stored here: the address is all that is kept.

Large picture and two lines (PPL.3). A source of Reddit or of an RSS or Atom feed whose item in
``sources`` says ``large_picture`` publishes the rows of its tab that have a picture as media
rows (plugin API 1.5.0: ``layout`` ``media``, the row's ``image`` and a ``summary``): the item's
description or text, cleaned to plain words by :func:`_summary` (no markup or entities, no leading
repeat of the title, at most :data:`SUMMARY` characters, cut at a word). The switch is that
source's own consent to its pictures, so it does not wait for ``card1_pictures``; with it off (the
default) the rows are exactly what they were. A row whose item has no picture stays an ordinary
row, and Hacker News and Lobsters, which give none, are never media rows whatever the setting
says. The summary is kept in the ``source`` record beside the picture it goes with (an item with
no picture keeps none), so Keep draws the card again without reading a source.

Every 30 minutes and on ``refresh`` each source is read once (a source written twice is one tab)
with a timeout and a size cap. The newest 15 items of a source are one ``source`` record, named by
its place in the list (:data:`PLACES`), written only after the read worked, so a source that fails
keeps its last items, in whatever place it now is. One glance
surface, ``plugin:feeds:card-1``: a ``Tabs`` with a tab per source and, in each, a ``List`` of rows
(title, address, and a quiet line of figures: age, points, comments, site). A source that failed
adds a ``SourceHealthBadge`` above its rows. The surface expires after three hours, so a card
the plugin stopped refreshing does not linger with old news. A card with no row in any tab (every
feed empty, or failing with nothing read before, or no source left) is taken down, and comes back
with the first row.

A failing source never stops the others. A run in which every source failed publishes what it has
and then raises with each reason, so the run is recorded as failed and says why.

Keep (PLG.50). Every row carries the action ``keep`` with only ``{"source": <record id>, "item":
<the row's id>}``, a hash of its address: the handler looks the item up in its own ``source``
record, never trusting a row the client sent. Where it goes is the card's ``card1_keep``
(``Karakeep``, the default, or ``Notes``). Karakeep: ``ctx.call_tool("karakeep", "save_link")``
with the address and the card's ``card1_tags`` and no note (``tools:karakeep.save_link``, the
one tool it may call); Karakeep's "already in Karakeep" is a save too, so both read *In Karakeep*.
With Karakeep turned off or not installed (``ToolUnavailable`` ``off`` or ``missing``), or the
card set to Notes, it writes a note itself (``objects:create``: the row's title as the note's,
a link card with the address alone, so the title shows once, the source's name and the comments
address), with no assistant and no model: *Kept*.
What was kept is a ``kept`` record by the address's id, so the word survives a refresh and a
second press does nothing; Karakeep refusing or down marks the row *Could not keep* with *Try
again*, publishes the card and raises, so the run is recorded failed and nothing is saved twice.
A kept record whose row left every feed is forgotten after :data:`KEPT_DAYS`.
"""

import base64
import hashlib
import html.parser
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

TIMEOUT_SECONDS = 10
MAX_BYTES = 1_000_000  # a feed or the front page is well under this; more is not one
USER_AGENT = "GlueOS-feeds/0.1.0"
SOURCES, ITEMS, SHOW_FIRST = 20, 15, 6
SUMMARY = 280  # the most a media row's summary may say (plugin API 1.5.0)
PICTURE_KINDS = ("feed", "reddit")  # the sources that give pictures, so may switch on the large row
# The record of the source in each place of the list, named as when the places were settings.
PLACES = [f"card{c}-source{m}" for c in (1, 2, 3) for m in range(1, 7)]
PLACES += ["more-source1", "more-source2"]
CARD = "1"
HN_ADDRESS = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=15"
HN_COMMENTS = "https://news.ycombinator.com/item?id="
# Hacker News rows open their comments page directly, and Keep saves that same link.
STAY = timedelta(hours=3)
COLOURS = ["1", "3", "4", "5", "6"]  # Hacker News is "2"; the others in this order
ADDRESS = re.compile(r"https?://[^\s]+")
LOBSTERS = re.compile(r"lobsters(?::([\w+.-]{1,30}))?", re.IGNORECASE)
SUBREDDIT = re.compile(r"r/(\w{2,21})(?:\s+(hot|new|top)(?:\s+(day|week))?)?", re.IGNORECASE)
LOBSTERS_SITE = "https://lobste.rs"
REDDIT_API, REDDIT_TOKEN = "https://oauth.reddit.com", "https://www.reddit.com/api/v1/access_token"
REDDIT_WEB = "https://www.reddit.com"
TOKEN_MARGIN = timedelta(minutes=1)  # a token about to run out is asked for again
REDDIT_NEEDS_APP = "Reddit needs an app: add its name, id and secret in this plugin's settings"
REDDIT_SILENT = "Reddit is not answering"
SOURCE_WORDS = "Write lobsters, lobsters:tag, or r/subreddit with hot, new, top day or top week"
KEEP, KARAKEEP, NOTES = "keep", "Karakeep", "Notes"
IN_KARAKEEP, KEPT, NOT_KEPT, TRY_AGAIN = "In Karakeep", "Kept", "Could not keep", "Try again"
KEPT_DAYS = 30  # a kept row that left every feed is remembered this long, then forgotten
ROW_ID = re.compile(r"[0-9a-f]{16}")
SOURCE_ID = re.compile(r"card[1-3]-source[1-6]|more-source[12]")
OLD_CARDS = ("2", "3")  # the surfaces of the second and third card, retired once (WEB.167)
OLD_RECORDS = ("card2-", "card3-")
MOVED = "moved"


class FeedsError(Exception):
    """Every source of this run failed; the words are for the owner, never with an address."""

    for_owner = True


class SourceError(Exception):
    """One source could not be read; the message is its tab's line, in plain words."""


class KeepError(Exception):
    """A row could not be kept; the words are for the owner (Karakeep's own, or why)."""

    for_owner = True


def handle(ctx, trigger, payload):
    if trigger["type"] == "action" and trigger["id"] == KEEP:
        return keep(ctx, payload)
    cards = read_cards(ctx.config)
    stored = {r.id: r.data for r in ctx.query_records("source", limit=200)}
    live = {}  # (kind, address) -> what was read, or why not: one read per source per run
    reads, failed = 0, 0
    for card in cards:
        for source in card["sources"]:
            reads, failed = reads + 1, failed + _refresh(ctx, source, stored, live)
    present = {s["id"] for c in cards for s in c["sources"]}
    for gone in stored.keys() - present:  # a source taken out of the settings leaves nothing behind
        ctx.delete_record("source", gone)
    reddit = any(s["kind"] == "reddit" for c in cards for s in c["sources"])
    if not (reddit and _app(ctx.config)):
        ctx.delete_record("token", "reddit")  # nothing to read Reddit for: nothing kept
    kept = _kept(ctx)
    _forget(ctx, kept, cards)
    _publish(ctx, cards, kept)
    _retire_old_cards(ctx, stored)
    if reads and failed == reads:
        why = dict.fromkeys(s["data"]["error"] for c in cards for s in c["sources"])
        raise FeedsError("No source could be read: " + "; ".join(why))
    return {"cards": len(cards), "sources": reads, "failed": failed} if cards else None


def _retire_old_cards(ctx, stored):
    """Once, on an install whose records are of cards 2 and 3: their surfaces (published before WEB.167) end
    now, instead of lingering for their last three hours beside the one card that has their tabs."""
    if ctx.query_records(MOVED, limit=1) or not any(r.startswith(OLD_RECORDS) for r in stored):
        return
    for n in OLD_CARDS:
        ctx.publish_surface(
            "glance",
            [{"id": "root", "component": "Column", "children": []}],
            surface_id=f"plugin:feeds:card-{n}",
            expires_at=_stamp(ctx.at - timedelta(seconds=1)),
        )
    ctx.put_record(MOVED, {"at": _stamp(ctx.at)}, record_id="one-card")


def _publish(ctx, cards, kept):
    if not cards:
        ctx.remove_surface(f"plugin:feeds:card-{CARD}")
    for card in cards:
        surface_id = f"plugin:feeds:card-{card['n']}"
        if not any(source["data"]["items"] for source in card["sources"]):
            ctx.remove_surface(surface_id)
            continue
        shown, at = surface(ctx, card, kept), _stamp(ctx.at + STAY)
        ctx.publish_surface("glance", shown, surface_id=surface_id, expires_at=at)


# --- keep ---


def keep(ctx, payload):
    """Keep one row: in Karakeep or as a note, once (see the module docstring)."""
    source_id, row = payload.get("source"), payload.get("item")
    if not (isinstance(source_id, str) and SOURCE_ID.fullmatch(source_id)) or not (
        isinstance(row, str) and ROW_ID.fullmatch(row)
    ):
        raise KeepError("That row is not one of this plugin's")
    cards = read_cards(ctx.config)
    stored = {r.id: r.data for r in ctx.query_records("source", limit=200)}
    # its own record first; the others too, as a source moved in the settings is still in its old one
    places = [stored.get(source_id), *stored.values()]
    data, item = next(
        ((d, i) for d in places if d for i in d["items"] if row_id(i["address"]) == row),
        (None, None),
    )
    if not cards or data is None or item is None:
        raise KeepError("That row is no longer in its feed: refresh the card")
    kept = _kept(ctx)
    held = kept.get(row)
    if held and held["to"] != "failed":
        return {"done": _word(held)}  # a second press: already kept, nothing to do
    to, tags = _destination(ctx.config)
    record = {"address": item["address"], "title": item["title"], "at": _stamp(ctx.at),
              "object_id": None}  # fmt: skip
    failure = None
    if to == KARAKEEP:
        try:
            answer = ctx.call_tool("karakeep", "save_link", {"url": item["address"], **tags})
        except Exception as error:
            if getattr(error, "reason", None) in ("off", "missing"):
                to = NOTES  # Karakeep is not there: the row becomes a note
            else:
                failure = _words(error)
        else:
            if isinstance(answer, dict) and answer.get("saved") is True:
                record["to"] = "karakeep"
            else:  # Karakeep's own gate said no (Autonomy): its words say why
                said = answer.get("done") if isinstance(answer, dict) else None
                failure = said if isinstance(said, str) and said else "Karakeep did not save it"
    if to == NOTES and failure is None:
        note = ctx.create_object("note", title=item["title"][:300],
                                 blocks={"version": 1, "blocks": _note(item, data)})  # fmt: skip
        record.update(to="note", object_id=note["id"])
    if failure is not None:
        record["to"] = "failed"
    ctx.put_record("kept", record, record_id=f"kept-{row}")
    kept[row] = record
    for card_ in cards:
        for source in card_["sources"]:
            source["data"] = _shown_data(source, stored)
    _publish(ctx, cards, kept)
    if failure is not None:
        raise KeepError(f"{NOT_KEPT}: {failure}")
    return {"done": _word(record)}


def row_id(address):
    """A row's id: the first 16 hex digits of its address's SHA-256 (what a Keep press sends)."""
    return hashlib.sha256(address.encode()).hexdigest()[:16]


def _destination(config):
    """``(Karakeep or Notes, {"tags": [...]} or {})`` from the card's settings."""
    to = config.get("card1_keep")
    to = NOTES if isinstance(to, str) and to.strip().lower() == "notes" else KARAKEEP
    text = config.get("card1_tags")
    tags = []
    for tag in (text if isinstance(text, str) else "").split(","):
        tag = " ".join(tag.split())[:100]
        if tag and tag not in tags:
            tags.append(tag)
    return to, ({"tags": tags[:10]} if tags else {})


def _note(item, data):
    """The note a kept row becomes: the address alone (the title is the note's), then its source."""
    lines = [f"From {data['name']}"]
    if item.get("comments_address") and item["comments_address"] != item["address"]:
        lines.append(f"[Comments]({item['comments_address']})")
    card = {"type": "link_card", "url": item["address"]}
    return [card, {"type": "markdown", "text": " · ".join(lines)}]


def _kept(ctx):
    """``{row id: kept record}``, every kept row this plugin remembers."""
    found, after = {}, None
    while True:
        page = ctx.query_page("kept", after=after, limit=200)
        for r in page["records"]:
            found[r.id.removeprefix("kept-")] = r.data
        if not page["has_more"]:
            return found
        after = page["next_after"]


def _forget(ctx, kept, cards):
    """Forget a kept row that left every feed :data:`KEPT_DAYS` ago or more."""
    shown = {row_id(i["address"]) for c in cards for s in c["sources"]
             for i in s["data"]["items"]}  # fmt: skip
    for row, held in list(kept.items()):
        if row not in shown and _until(held["at"]) < ctx.at - timedelta(days=KEPT_DAYS):
            ctx.delete_record("kept", f"kept-{row}")
            del kept[row]


def _word(held):
    return IN_KARAKEEP if held["to"] == "karakeep" else KEPT


def _words(error):
    """Plain words for a failed call: a ``for_owner`` error's own, else a fixed line."""
    if getattr(type(error), "for_owner", False) is True or type(error).__name__ == "KarakeepError":
        return " ".join(str(error).split())[:200] or "Karakeep did not take it"
    return "Karakeep did not take it"


def _shown_data(source, stored):
    """What a card shows for ``source`` without reading it again: its record, else why not."""
    if data := _last(source, stored):
        return data
    why = source.get("why") or (
        "Write hn, or a web address that starts with http:// or https://"
        if source["kind"] == "bad" else "Not read yet"
    )  # fmt: skip
    return {"kind": source["kind"], "address": source["address"],
            "name": source["name"] or _host(source["address"]) or "Feed", "read_at": None,
            "error": why, "items": []}  # fmt: skip


def _last(source, stored):
    """What was last read from ``source``, in whatever place it then was, else ``None``."""
    same = (source["kind"], source["address"])
    return next((d for d in stored.values() if (d["kind"], d["address"]) == same), None)


# --- settings ---


def read_cards(config):
    """``[{n, name, sources: [{id, kind, address, name, large}]}]``: the one card, or none.
    A source written twice (the same kind and address) is its first place only."""
    sources, seen = [], set()
    for place, row in zip(PLACES, config.get("sources") or [], strict=False):
        text, name = row.get("source", "").strip(), row.get("name", "").strip()
        if text:
            source = {"id": place, **_source(text)}
            if name:
                source["name"] = name[:80]
            source["large"] = row.get("large_picture") is True and source["kind"] in PICTURE_KINDS
            if source["kind"] != "bad" and (source["kind"], source["address"]) in seen:
                continue
            seen.add((source["kind"], source["address"]))
            sources.append(source)
    if not sources:
        return []
    name = config.get("card1_name")
    name = name.strip() if isinstance(name, str) and name.strip() else "Feeds"
    return [{"n": CARD, "name": name, "sources": sources}]


def _source(text):
    if text.lower() == "hn":
        return {"kind": "hn", "address": HN_ADDRESS, "name": "Hacker News"}
    if found := LOBSTERS.fullmatch(text):
        tag = found.group(1)
        path = f"/t/{urllib.parse.quote(tag, safe='+')}" if tag else "/hottest"
        name = f"Lobsters: {found.group(1)}" if found.group(1) else "Lobsters"
        return {"kind": "lobsters", "address": f"{LOBSTERS_SITE}{path}.json", "name": name}
    if found := SUBREDDIT.fullmatch(text):
        sub, sort, span = found.group(1), (found.group(2) or "hot").lower(), None
        shown = sub
        if sort == "top":
            span = (found.group(3) or "day").lower()
        elif found.group(3):
            return {"kind": "bad", "address": "", "name": text[:40], "why": SOURCE_WORDS}
        query = (f"t={span}&" if span else "") + "limit=25&raw_json=1"
        name = f"r/{shown}" + ("" if sort == "hot" else f" {sort}") + (f" {span}" if span else "")
        return {"kind": "reddit", "address": f"{REDDIT_API}/r/{sub.lower()}/{sort}.json?{query}",
                "name": name}  # fmt: skip
    found = ADDRESS.search(text)
    if found is None or text[found.end() :].strip() or len(found.group()) > 2048:
        words = SOURCE_WORDS if re.match(r"(lobsters|r/)", text, re.IGNORECASE) else None
        return {"kind": "bad", "address": "", "name": text[:40], "why": words}
    return {"kind": "feed", "address": found.group(), "name": text[: found.start()].strip()[:80]}


# --- reading ---


def _refresh(ctx, source, stored, live):
    """Read ``source`` once, keep it in its record; whether it failed (1) or not (0)."""
    old = _last(source, stored)
    try:
        key = (source["kind"], source["address"])
        if key not in live:
            try:
                live[key] = _read(ctx, source, live)
            except SourceError as error:
                live[key] = error
        if isinstance(live[key], SourceError):
            raise live[key]
        items, title = live[key]
    except SourceError as error:
        name = source["name"] or (old["name"] if old else "") or _host(source["address"]) or "Feed"
        data = {"kind": source["kind"], "address": source["address"], "name": name,
                "read_at": old["read_at"] if old else None, "error": str(error)[:200],
                "items": old["items"] if old else []}  # fmt: skip
        failed = 1
    else:
        name = source["name"] or title or _host(source["address"]) or "Feed"
        data = {"kind": source["kind"], "address": source["address"], "name": name[:80],
                "read_at": _stamp(ctx.at), "error": None, "items": items}  # fmt: skip
        failed = 0
    if source["kind"] != "bad":
        ctx.put_record("source", data, record_id=source["id"])
    source["data"] = data
    return failed


def _read(ctx, source, live):
    """``(items, feed title)``; raises :class:`SourceError`."""
    kind = source["kind"]
    if kind == "bad":
        raise SourceError(
            source.get("why") or "Write hn, or a web address that starts with http:// or https://"
        )
    if kind == "reddit":
        return _reddit(ctx, source, live), None
    body = _get(source["address"])
    if kind == "hn":
        return _hacker_news(body), None
    if kind == "lobsters":
        return _lobsters(body), None
    return _feed(body, source["address"])


class Refused(SourceError):
    """The answer was HTTP 401 or 403."""


def _get(address, headers=None, data=None, follow=True):
    """The body of ``address`` (a POST when ``data`` is given). ``follow=False`` refuses to be
    redirected: a request that carries a password never goes anywhere it was not sent."""
    request = urllib.request.Request(
        address, data=data, headers={"User-Agent": USER_AGENT, "Accept": "*/*", **(headers or {})}
    )
    try:
        if follow:
            response = urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS)
        else:
            response = urllib.request.build_opener(_Stay).open(request, timeout=TIMEOUT_SECONDS)
        with response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise (Refused if error.code in (401, 403) else SourceError)(
            f"Answered HTTP {error.code}"
        ) from None
    except TimeoutError:
        raise SourceError("Took too long to answer") from None
    except (urllib.error.URLError, OSError) as error:
        if isinstance(getattr(error, "reason", None), TimeoutError):
            raise SourceError("Took too long to answer") from None
        raise SourceError("Could not be reached") from None
    if len(body) > MAX_BYTES:
        raise SourceError("Its answer is too large")
    return body


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the 3xx then reaches _get as an HTTPError


# --- Reddit: an app the owner registered, a token, oauth.reddit.com ---


def _reddit(ctx, source, live):
    app = _app(ctx.config)
    if app is None:
        raise SourceError(REDDIT_NEEDS_APP)
    token, fresh = _token(ctx, app, live)
    for again in (False, True):
        try:
            body = _get(source["address"], {"Authorization": f"Bearer {token}",
                                            "User-Agent": app["agent"]}, follow=False)  # fmt: skip
            break
        except Refused:
            if again or fresh:  # a token asked for in this run was refused: Reddit says no
                raise SourceError(REDDIT_SILENT) from None
            token, fresh = _token(ctx, app, live, renew=True)
    return _posts(body)


def _app(config):
    """``{id, secret, agent}`` of the owner's Reddit app, or ``None`` while one is not set."""
    got = [config.get(k) for k in ("reddit_app_name", "reddit_client_id", "reddit_client_secret")]
    if not all(isinstance(v, str) and v.strip() for v in got):
        return None
    name = re.sub(r"[^\w .-]", "", got[0]).strip()[:40]  # what a header may carry
    if not name:
        return None
    return {"id": got[1].strip(), "secret": got[2].strip(), "agent": f"{name}/1.0"}


def _token(ctx, app, live, renew=False):
    """``(token, asked for in this run)``: the kept one while it lasts, else a new one."""
    key = ("token", app["id"])
    if key in live and not (renew and not live[key][1]):
        return live[key]
    kept = next((r.data for r in ctx.query_records("token", limit=5) if r.id == "reddit"), None)
    if (
        kept
        and not renew
        and kept["client_id"] == app["id"]
        and _until(kept["expires_at"]) > ctx.at
    ):
        live[key] = (kept["token"], False)
        return live[key]
    login = base64.b64encode(f"{app['id']}:{app['secret']}".encode()).decode()
    try:
        body = _get(REDDIT_TOKEN, {"Authorization": f"Basic {login}", "User-Agent": app["agent"],
                                   "Content-Type": "application/x-www-form-urlencoded"},
                    b"grant_type=client_credentials", follow=False)  # fmt: skip
        answer = json.loads(body)
    except Refused:
        raise SourceError("Reddit did not accept the app's id and secret") from None
    except (SourceError, ValueError):
        raise SourceError(REDDIT_SILENT) from None
    token = answer.get("access_token") if isinstance(answer, dict) else None
    lasts = answer.get("expires_in") if isinstance(answer, dict) else None
    if not isinstance(token, str) or not token or len(token) > 500:
        raise SourceError(REDDIT_SILENT)
    lasts = lasts if isinstance(lasts, int) and not isinstance(lasts, bool) and lasts > 0 else 3600
    expires = _stamp(ctx.at + timedelta(seconds=lasts) - TOKEN_MARGIN)
    ctx.put_record(
        "token", {"client_id": app["id"], "token": token, "expires_at": expires}, record_id="reddit"
    )
    live[key] = (token, True)
    return live[key]


def _until(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _posts(body):
    try:
        children = json.loads(body)["data"]["children"]
    except (ValueError, KeyError, TypeError):
        children = None
    if not isinstance(children, list):
        raise SourceError("Did not answer with a list of posts")
    items = []
    for child in children:
        post = child.get("data") if isinstance(child, dict) else None
        if not isinstance(post, dict) or post.get("stickied") or not _text(post.get("title")):
            continue
        permalink = post.get("permalink")
        comments = (
            REDDIT_WEB + permalink
            if isinstance(permalink, str) and (permalink.startswith("/r/"))
            else None
        )
        comments = _web(comments)
        address = _web(post.get("url")) or comments
        if address is None:
            continue
        domain = _text(post.get("domain"))
        item = {"title": _text(post["title"])[:300], "address": address,
                "site": ("r/" + _text(post.get("subreddit")) if domain.startswith("self.")
                         else domain or _host(address))[:60]}  # fmt: skip
        if comments:
            item["comments_address"] = comments
        if picture := _https(post.get("thumbnail")):  # "self", "default", "nsfw"... are not one
            item["image"] = picture
            if summary := _summary(_markdown(post.get("selftext")), item["title"]):
                item["summary"] = summary
        for key, field in (("published", "created_utc"), ("points", "score"),
                           ("comments", "num_comments")):  # fmt: skip
            value = post.get(field)
            if isinstance(value, int | float) and not isinstance(value, bool):
                item[key] = max(int(value), 0)
        items.append(item)
    return items[:ITEMS]


def _lobsters(body):
    try:
        stories = json.loads(body)
    except ValueError:
        stories = None
    if not isinstance(stories, list):
        raise SourceError("Did not answer with a list of stories")
    items = []
    for story in stories:
        if not isinstance(story, dict) or not _text(story.get("title")):
            continue
        comments = _web(story.get("comments_url"))
        address = _web(story.get("url")) or comments
        if address is None:
            continue
        item = {"title": _text(story["title"])[:300], "address": address,
                "site": _host(address)[:60]}  # fmt: skip
        if comments:
            item["comments_address"] = comments
        if (stamp := _date(story.get("created_at"))) is not None:
            item["published"] = stamp
        for key, field in (("points", "score"), ("comments", "comment_count")):
            if isinstance(story.get(field), int) and not isinstance(story[field], bool):
                item[key] = max(story[field], 0)
        items.append(item)
    return items[:ITEMS]


def _hacker_news(body):
    try:
        hits = json.loads(body).get("hits")
    except (ValueError, AttributeError):
        hits = None
    if not isinstance(hits, list):
        raise SourceError("Did not answer with the front page")
    items = []
    for hit in hits:
        if not isinstance(hit, dict) or not _text(hit.get("title")) or not hit.get("objectID"):
            continue
        comments = HN_COMMENTS + urllib.parse.quote(str(hit["objectID"]), safe="")
        article = _web(hit.get("url"))
        site = _host(article) if article else "news.ycombinator.com"
        item = {"title": _text(hit["title"])[:300], "address": comments,
                "comments_address": comments, "site": site}  # fmt: skip
        for key, field in (("published", "created_at_i"), ("points", "points"),
                           ("comments", "num_comments")):  # fmt: skip
            if isinstance(hit.get(field), int) and not isinstance(hit[field], bool):
                item[key] = max(hit[field], 0)
        items.append(item)
    return items[:ITEMS]


def _feed(body, base):
    if re.search(rb"<!ENTITY", body):  # the one thing in XML that can make a small file huge
        raise SourceError("Is not an RSS or Atom feed it can read")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise SourceError("Is not an RSS or Atom feed it can read") from None
    top = next((c for c in root if _local(c) == "channel"), root)
    title = next((_text(c.text) for c in top if _local(c) == "title"), "")
    if _local(root) not in ("rss", "feed", "rdf"):
        raise SourceError("Is not an RSS or Atom feed it can read")
    items = []
    for node in root.iter():
        if _local(node) not in ("item", "entry"):
            continue
        found = {_local(c): c for c in reversed(list(node))}  # the first child of each name wins
        link = _link(node, base)
        name = _text("".join(found["title"].itertext())) if "title" in found else ""
        if not name or not link:
            continue
        item = {"title": name[:300], "address": link, "site": _host(link)}
        stamp = next((_date(found[k].text) for k in ("pubdate", "published", "updated", "date")
                      if k in found), None)  # fmt: skip
        if stamp is not None:
            item["published"] = stamp
        if picture := _picture(node, base):
            item["image"] = picture
            if summary := _summary(_describe(node), item["title"]):
                item["summary"] = summary
        if "comments" in found and (
            comments := _web(urllib.parse.urljoin(base, _text(found["comments"].text)))
        ):
            item["comments_address"] = comments
        items.append(item)
    items.sort(key=lambda i: -i.get("published", 0))  # stable: undated items keep their order
    return items[:ITEMS], title or None


def _link(node, base):
    for child in node:
        if _local(child) != "link":
            continue
        if child.get("href") and child.get("rel", "alternate") == "alternate":
            return _web(urllib.parse.urljoin(base, child.get("href").strip()))
        if _text(child.text):
            return _web(urllib.parse.urljoin(base, _text(child.text)))
    guid = next((c for c in node if _local(c) == "guid" and c.get("isPermaLink") != "false"), None)
    return _web(_text(guid.text)) if guid is not None else None


def _date(text):
    text = _text(text)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            when = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return int((when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp())


def _local(node):
    tag = node.tag if isinstance(node.tag, str) else ""
    return tag.rsplit("}", 1)[-1].lower()


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _web(value):
    """``value`` when it is a web address a row may link to, else ``None``."""
    value = value.strip() if isinstance(value, str) else ""
    return value if len(value) <= 2048 and re.fullmatch(r"https?://[^\s]+", value) else None


def _https(value):
    """``value`` when it is a secure web address a row's picture may load from, else ``None``."""
    value = value.strip() if isinstance(value, str) else ""
    return value if len(value) <= 2048 and re.fullmatch(r"https://[^\s]+", value) else None


def _picture(node, base):
    """The picture an item of a feed names itself, as an ``https`` address, else ``None``.

    ``media:thumbnail``, then ``media:content`` of an image (``medium`` or ``type``), then an
    ``enclosure`` (or Atom's ``rel="enclosure"`` link) of an image type; the media elements may
    sit in a ``media:group``. A relative address is read against the feed's.
    """
    found = {"thumbnail": [], "content": [], "enclosure": []}
    for child in node:
        for part in child if _local(child) == "group" else [child]:
            name = _local(part)
            kind = (part.get("type") or "").lower()
            if name == "thumbnail":
                found["thumbnail"].append(part.get("url"))
            elif name == "content" and (
                (part.get("medium") or "").lower() == "image" or kind.startswith("image/")
            ):
                found["content"].append(part.get("url"))
            elif name == "enclosure" and kind.startswith("image/"):
                found["enclosure"].append(part.get("url"))
            elif name == "link" and part.get("rel") == "enclosure" and kind.startswith("image/"):
                found["enclosure"].append(part.get("href"))
    for address in (a for kind in found.values() for a in kind):
        if isinstance(address, str) and (
            picture := _https(urllib.parse.urljoin(base, address.strip()))
        ):
            return picture
    return None


def _describe(node):
    """The words an item of a feed says about itself, still marked up: its ``description`` or
    Atom ``summary``, else its ``content`` (or ``content:encoded``), else ``media:description``.
    Atom's ``content`` is not ``media:content``, which is a picture with a ``url``."""
    for names in (("description", "summary"), ("content", "encoded"), ("description",)):
        for child in node:
            name = _local(child)
            if (
                name in names
                and not child.get("url")
                and (text := "".join(child.itertext()).strip())
            ):
                return text
    return ""


class _Plain(html.parser.HTMLParser):
    """Markup to words: its text, a space where a block or line ends, no script or style."""

    BREAKS = {"p", "div", "br", "li", "ul", "ol", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
              "blockquote", "pre", "table", "figure", "figcaption", "hr"}  # fmt: skip
    SKIP = {"script", "style", "head", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        self.skipping += tag in self.SKIP
        if tag in self.BREAKS:
            self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag in self.BREAKS:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        self.skipping = max(self.skipping - (tag in self.SKIP), 0)
        if tag in self.BREAKS:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def _plain(markup):
    """``markup`` (HTML, or a feed's text with entities) as plain words on one line."""
    parser = _Plain()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # a page the parser can't follow is still words: take them as they are
        return _text(re.sub(r"<[^>]*>", " ", markup))
    return _text("".join(parser.parts))


def _markdown(text):
    """A Reddit post's markdown as plain words: links and pictures as their text, no markers."""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"(?m)^\s{0,3}(?:#{1,6}|>|[*+-]|\d+[.)])\s+", "", text)
    text = re.sub(r"https?://\S+", " ", text)
    return re.sub(r"[*_~`]+", "", text)


def _summary(markup, title):
    """The plain words of a row's second line from a description, or ``None`` when it has none:
    markup and entities gone, one line, without a leading repeat of ``title``, and cut at
    :data:`SUMMARY` characters on a word, with an ellipsis."""
    words = _plain(markup)
    head = re.sub(r"[\s\W]+$", "", title)
    if head and words.lower().startswith(head.lower()) and not words[len(head) :][:1].isalnum():
        words = words[len(head) :].lstrip(" :–—-.·|")
    if len(words) > SUMMARY:
        words = words[: SUMMARY - 1]
        cut = words.rfind(" ")
        words = (words[:cut] if cut > SUMMARY // 2 else words).rstrip(" ,;:–—-.") + "…"
    return words or None


def _host(address):
    return (urllib.parse.urlsplit(address).hostname or "").removeprefix("www.")


def _stamp(when):
    return when.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- the card ---


def surface(ctx, card, kept=None):
    """The components of one card: Tabs when it has two sources or more, a Column otherwise."""
    kept = kept or {}
    to, _ = _destination(ctx.config)
    pictures = ctx.config.get("card1_pictures") is True
    parts, tabs = [], []
    for m, source in enumerate(card["sources"]):
        data = source["data"]
        ids = [f"badge{m}", f"list{m}"]
        children = []
        if data["error"]:
            badge = {"id": ids[0], "component": "SourceHealthBadge", "source": data["name"],
                     "status": "degraded" if data["items"] else "failing",
                     "detail": _detail(ctx, data)}  # fmt: skip
            if data["read_at"]:
                badge["lastOkAt"] = data["read_at"]
            children.append(badge)
        if data["items"]:
            title = None if len(card["sources"]) > 1 else data["name"]
            children.append(
                _list(
                    ctx,
                    ids[1],
                    data,
                    title,
                    (source["id"], to, kept, pictures, source.get("large") is True),
                )
            )
        elif not data["error"]:
            children.append({"id": ids[1], "component": "Text", "variant": "caption",
                             "text": "Nothing in this feed right now"})  # fmt: skip
        parts += children
        tab = {"id": f"tab{m}", "component": "Column", "children": [c["id"] for c in children]}
        tabs.append((source, tab))
    if len(tabs) == 1:
        return [{**tabs[0][1], "id": "root"}, *parts]
    entries = []
    for m, (source, tab) in enumerate(tabs):
        name = source["data"]["name"]
        entries.append({"label": name, "child": tab["id"], "color": _colour(m, source),
                        "letter": _letter(name)})  # fmt: skip
    return [{"id": "root", "component": "Tabs", "tabs": entries}, *(t for _, t in tabs), *parts]


def _list(ctx, cid, data, title, keeping):
    source_id, to, kept, pictures, large = keeping
    rows = []
    for item in data["items"]:
        figures = [_age(ctx.at, item["published"])] if "published" in item else []
        if "points" in item:
            figures.append(_count(item["points"], "point"))
        if "comments" in item:
            figures.append(_count(item["comments"], "comment"))
        if item.get("site"):
            figures.append(item["site"][:32])
        row = {"title": item["title"], "address": item["address"]}
        if figures:
            row["figures"] = figures[:4]
        if large and item.get("image"):  # the switch is its own consent to this source's pictures
            row.update(layout="media", image={"url": item["image"]})
            if item.get("summary"):
                row["summary"] = item["summary"]
        elif pictures and item.get("image"):
            row["image"] = {"url": item["image"]}
        rows.append(_keepable(row, source_id, to, kept.get(row_id(item["address"]))))
    return {"id": cid, "component": "List", "items": rows, **({"title": title} if title else {}),
            **({"showFirst": SHOW_FIRST} if len(rows) > SHOW_FIRST else {})}  # fmt: skip


def _keepable(row, source_id, to, held):
    """``row`` with its Keep: the button, the done word once kept, or Try again after a failure."""
    context = {"source": source_id, "item": row_id(row["address"])}
    action = {"event": {"name": f"feeds.{KEEP}", "context": context}}
    row = {**row, "action": {"label": "Keep", "icon": "bookmark", "action": action},
           "doneLabel": IN_KARAKEEP if to == KARAKEEP else KEPT}  # fmt: skip
    if held is None:
        return row
    if held["to"] == "failed":
        return {**row, "caption": NOT_KEPT, "failed": True,
                "action": {"label": TRY_AGAIN, "action": action}}  # fmt: skip
    return {**row, "doneLabel": _word(held), "done": True}


def _detail(ctx, data):
    if not data["read_at"]:
        return f"{data['error']}. Nothing has been read from it yet."
    when = _age(
        ctx.at, int(datetime.fromisoformat(data["read_at"].replace("Z", "+00:00")).timestamp())
    )
    return (
        f"{data['error']}. Showing what was read {'just now' if when == 'now' else when + ' ago'}."
    )


def _colour(m, source):
    return "2" if source["kind"] == "hn" else COLOURS[m % len(COLOURS)]


def _letter(name):
    return next((c.upper() for c in name if c.isascii() and c.isalnum()), "F")


def _count(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def _age(now, then):
    seconds = max(int(now.timestamp()) - then, 0)
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            return f"{seconds // size} {unit}"
    return "now"
