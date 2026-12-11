"""Hacker News and any RSS or Atom feed, as up to three cards of tabs on Home. No model calls.

Settings (flat, because the settings page draws text, number and yes/no fields only): for each
card ``card<n>_name`` and ``card<n>_source1`` to ``card<n>_source6``. A source is ``hn`` (the
Hacker News front page) or a web address with an optional name before it: ``Dev blog
https://example.com/feed.xml``. A card needs two or more sources to show tabs; with one it is a
plain list.

Every 30 minutes and on ``refresh`` (every card, or one: ``{"card": "2"}``) each source is read
once (a source two cards share is read once per run) with a timeout and a size cap. The newest
15 items of a source are one ``source`` record (``card<n>-source<m>``), written only after the
read worked, so a source that fails keeps its last items. One glance surface per card,
``plugin:feeds:card-<n>``: a ``Tabs`` with a tab per source and, in each, a ``List`` of rows
(title, address, and a quiet line of figures: age, points, comments, site). A source that failed
adds a ``SourceHealthBadge`` above its rows. The surface expires after three hours, so a card
the owner removed, or one the plugin stopped refreshing, does not linger with old news.

A failing source never stops the others. A run in which every source failed publishes the cards
(each tab says why) and then raises, so the run is recorded as failed.
"""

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
CARDS, SOURCES, ITEMS, SHOW_FIRST = 3, 6, 15, 6
HN_ADDRESS = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=15"
HN_COMMENTS = "https://news.ycombinator.com/item?id="
STAY = timedelta(hours=3)
COLOURS = ["1", "3", "4", "5", "6"]  # Hacker News is "2"; the others in this order
ADDRESS = re.compile(r"https?://[^\s]+")


class FeedsError(Exception):
    """Every source of this run failed; the words are for the owner, never with an address."""

    for_owner = True


class SourceError(Exception):
    """One source could not be read; the message is its tab's line, in plain words."""


def handle(ctx, trigger, payload):
    only = payload.get("card") if trigger["type"] == "action" else None
    only = None if only is None else str(only)
    cards = [c for c in read_cards(ctx.config) if only in (None, c["n"])]
    stored = {r.id: r.data for r in ctx.query_records("source", limit=200)}
    live = {}  # (kind, address) -> what was read, or why not: one read per source per run
    reads, failed = 0, 0
    for card in cards:
        for source in card["sources"]:
            reads, failed = reads + 1, failed + _refresh(ctx, source, stored, live)
    if only is None:  # a source taken out of the settings leaves nothing behind
        kept = {s["id"] for c in cards for s in c["sources"]}
        for gone in stored.keys() - kept:
            ctx.delete_record("source", gone)
    for card in cards:
        shown, at = surface(ctx, card), _stamp(ctx.at + STAY)
        ctx.publish_surface(
            "glance", shown, surface_id=f"plugin:feeds:card-{card['n']}", expires_at=at
        )
    if reads and failed == reads:
        raise FeedsError("No source could be read: every tab says why")
    return {"cards": len(cards), "sources": reads, "failed": failed} if cards else None


# --- settings ---


def read_cards(config):
    """``[{n, name, sources: [{id, kind, address, name}]}]`` for each card with a source."""
    cards = []
    for n in range(1, CARDS + 1):
        sources = []
        for m in range(1, SOURCES + 1):
            text = config.get(f"card{n}_source{m}")
            if isinstance(text, str) and text.strip():
                sources.append({"id": f"card{n}-source{m}", **_source(text.strip())})
        if sources:
            name = config.get(f"card{n}_name")
            name = name.strip() if isinstance(name, str) and name.strip() else f"Feeds {n}"
            cards.append({"n": str(n), "name": name, "sources": sources})
    return cards


def _source(text):
    if text.lower() == "hn":
        return {"kind": "hn", "address": HN_ADDRESS, "name": "Hacker News"}
    found = ADDRESS.search(text)
    if found is None or text[found.end() :].strip() or len(found.group()) > 2048:
        return {"kind": "bad", "address": "", "name": text[:40]}  # fails on its tab, says why
    return {"kind": "feed", "address": found.group(), "name": text[: found.start()].strip()[:80]}


# --- reading ---


def _refresh(ctx, source, stored, live):
    """Read ``source`` once, keep it in its record; whether it failed (1) or not (0)."""
    old = stored.get(source["id"])
    if old and (old["kind"], old["address"]) != (source["kind"], source["address"]):
        old = None  # another source now sits in this place
    try:
        key = (source["kind"], source["address"])
        if key not in live:
            try:
                live[key] = _read(source)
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


def _read(source):
    """``(items, feed title)``; raises :class:`SourceError`."""
    if source["kind"] == "bad":
        raise SourceError("Write hn, or a web address that starts with http:// or https://")
    body = _get(source["address"])
    if source["kind"] == "hn":
        return _hacker_news(body), None
    return _feed(body, source["address"])


def _get(address):
    request = urllib.request.Request(address, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise SourceError(f"Answered HTTP {error.code}") from None
    except TimeoutError:
        raise SourceError("Took too long to answer") from None
    except (urllib.error.URLError, OSError) as error:
        if isinstance(getattr(error, "reason", None), TimeoutError):
            raise SourceError("Took too long to answer") from None
        raise SourceError("Could not be reached") from None
    if len(body) > MAX_BYTES:
        raise SourceError("Its answer is too large")
    return body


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
        address = _web(hit.get("url")) or comments
        site = _host(address) if address != comments else "news.ycombinator.com"
        item = {"title": _text(hit["title"])[:300], "address": address,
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


def _host(address):
    return (urllib.parse.urlsplit(address).hostname or "").removeprefix("www.")


def _stamp(when):
    return when.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- the card ---


def surface(ctx, card):
    """The components of one card: Tabs when it has two sources or more, a Column otherwise."""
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
            children.append(
                _list(ctx, ids[1], data, None if len(card["sources"]) > 1 else data["name"])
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


def _list(ctx, cid, data, title):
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
        rows.append(row)
    return {"id": cid, "component": "List", "items": rows, **({"title": title} if title else {}),
            **({"showFirst": SHOW_FIRST} if len(rows) > SHOW_FIRST else {})}  # fmt: skip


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
