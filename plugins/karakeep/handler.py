"""The owner's Karakeep (karakeep-app/karakeep, a self-hosted bookmark and read-later app).

Four assistant tools, no model calls: ``save_link`` keeps a link with the owner's note and tags,
``search`` finds bookmarks, ``recent`` lists the latest ones, ``read`` returns the text Karakeep
stored of one.

A curator (PLG.43, #704), hybrid: on its Sunday cron or ``suggest-something-to-read`` this handler
picks the candidates (unread, not marked *read*, not suggested in the last :data:`QUIET_DAYS`,
not in a not-interested backoff, at most :data:`CANDIDATES_MAX`) and the owner's latest notes,
and ``prompt.md`` chooses three to five that fit those notes and stores them in ``suggested``.
The handler draws the Home card from the pending records (collection ``pending``: new picks add
beside the card's pending ones instead of replacing them) right after the prompt (the ``later``
trigger), on its :data:`PUBLISH` cron and after every press (:func:`draw`), so the card keeps one
shape and each row's buttons carry that bookmark's own id. Its buttons are ``handler_only`` actions answered
here at once: ``open`` makes (or reopens) a note with the bookmark's link card and opens it,
``mark-read`` tags the bookmark ``read`` in Karakeep (it stays where it is, unarchived),
``not-interested`` leaves Karakeep untouched and puts the bookmark in an exponential backoff
(:data:`BACKOFF_BASE_DAYS`, doubling on each press, capped at :data:`BACKOFF_MAX_DAYS`); both
take it off the card now. A card with no pick left, or none yet, is taken down until the next
picks.

Karakeep's official API (``packages/open-api/karakeep-openapi-spec.json``, served at
``<address>/api/v1`` with ``Authorization: Bearer <API key>``):

- ``POST /bookmarks`` with ``{"type": "link", "url", "note"}`` answers 201 and the new
  ``Bookmark``, or 200 and the one that already holds that URL (the note is then not written).
  Tags are not part of it: ``POST /bookmarks/{id}/tags`` with ``{"tags": [{"tagName"}]}`` attaches
  them, making any that do not exist. ``PATCH /bookmarks/{id}`` with ``{"note"}`` adds the
  owner's note to a bookmark that was already there, after the note it had.
- ``GET /bookmarks/search?q=&limit=`` (relevance) and ``GET /bookmarks?sortOrder=desc&limit=``
  (newest first, ``archived`` to filter) answer ``{"bookmarks", "nextCursor"}``; one page is read,
  with ``includeContent=false``.
- ``GET /bookmarks/{id}`` is the bookmark (404 when there is none) and
  ``GET /bookmarks/{id}/content?format=text&maxChars=`` its readable text, one chunk with
  ``truncated``. A Karakeep from before that endpoint answers it 404 for a bookmark that exists:
  the text is then the bookmark's own (``includeContent=true``): a link's crawled
  ``htmlContent`` without its tags, a text bookmark's ``text``, an asset's ``content``.
- 401 is the API key refused; 429 Karakeep asking to wait.

- A bookmark the owner is done with is tagged ``read`` (``POST /bookmarks/{id}/tags``) and stays
  unarchived; the curator suggests neither a bookmark it acted on nor one that already carries
  that tag.

``save_link`` and ``mark-read`` change Karakeep, so they ask ``ctx.gate`` for ``karakeep_write``
before any request: ``save_link`` acts only on ``allow``; ``mark-read`` is the owner pressing a
button, so it acts on ``ask`` too and stops only on ``deny``. A failure only the owner can fix
(address, key, Karakeep down) raises, in plain words and never with the key in them.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from html.parser import HTMLParser

CLASS = "karakeep_write"
READS = ("search", "recent", "read")  # anything else changes Karakeep, so it asks the gate first
LIMIT_DEFAULT = 10
READ_MAX = 20_000
TIMEOUT_SECONDS = 10
CHECK_TIMEOUT = 6  # the settings page's check: one call, well under the server's 15 s
MAX_BYTES = 8_000_000  # a bookmark with its crawled page can be a few MB

SUGGEST = "suggest-something-to-read"
PUBLISH = "*/30 * * * *"  # upkeep cron: draws the Home card from the picks the prompt stored
READ_TAG = "read"  # the Karakeep tag mark-read puts on a bookmark, and what keeps it unsuggested
SURFACE = "plugin:karakeep:glance"
ID = "karakeep"
HEAD_SLOT = "object.head"
HEAD_TAGS = 3  # of the bookmark's tags, on its card's quiet line
UNREAD_READ = 50  # the newest unread bookmarks the curator looks at
CANDIDATES_MAX = 15  # what the prompt chooses from
NOTES_MAX = 20  # the owner's latest notes the prompt is pointed at
QUIET_DAYS = 28  # a bookmark suggested in the last four weeks is not suggested again
BATCH = timedelta(hours=1)  # the picks one suggestion run stored, counted back from the newest
PENDING_MAX = 30  # rows the Home card's List (showFirst) holds at once
BACKOFF_BASE_DAYS = 28  # first Not interested: hidden four weeks; doubles per press
BACKOFF_MAX_DAYS = 365  # a bookmark never disappears for longer than a year
EXCERPT_MAX = 300
BOOKMARK_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


class KarakeepError(Exception):
    """Karakeep could not be reached or refused the request; the message is in plain words."""


class NotFound(KarakeepError):
    pass


class KeyRefused(KarakeepError):
    """Karakeep answered and refused the API key."""

    for_owner = True  # plain words, no key: what the owner is shown (feeds' Keep reads it)


class Unreachable(KarakeepError):
    """Nothing answered at the address, or what answered is not Karakeep (not JSON)."""

    for_owner = True  # plain words, no key: what the owner is shown (feeds' Keep reads it)


class Fenced(KarakeepError):
    """Gluos kept the plugin from the address (its 403 says ``X-Gluos-Refused``): the plugin's
    network permission, not the address or the key."""

    for_owner = True  # plain words, no key: what the owner is shown (feeds' Keep reads it)


def handle(ctx, trigger, payload):
    if trigger["type"] == "check":  # the settings page, settings typed or saved: reads only
        return check(ctx)
    if trigger["type"] == "later":
        draw(ctx)
        return None  # redraw after the prompt stored the picks, no prompt run follows
    if trigger["type"] == "cron" and trigger.get("expr") == PUBLISH:
        sync_all_highlights(ctx)
        sync_all_heads(ctx)
        draw(ctx)
        return None  # upkeep only: highlights and heads synced, card redrawn, no prompt run follows
    if trigger["type"] != "tool":
        return curate(ctx, trigger, payload)
    tool = trigger["name"]
    if tool not in READS:
        verdict = ctx.gate(CLASS).verdict
        if verdict != "allow":
            why = "is turned off" if verdict == "deny" else "asks first"
            return {"done": f"Didn't save the link in Karakeep: Karakeep write {why} in Autonomy",
                    "saved": False}  # fmt: skip
    return {"save_link": save_link, "search": search, "recent": recent, "read": read}[tool](
        _karakeep(ctx), payload
    )


def _base(ctx):
    return ctx.config["base_url"].rstrip("/").removesuffix("/api/v1")


def _karakeep(ctx):
    return (_base(ctx) + "/api/v1", ctx.config["api_key"])


def save_link(karakeep, payload):
    note = payload.get("note")
    body = {"type": "link", "url": payload["url"], "source": "api"}
    if note:
        body["note"] = note
    status, bookmark = _call(karakeep, "POST", "/bookmarks", body, status=True)
    bookmark_id = _id(bookmark)
    path = f"/bookmarks/{urllib.parse.quote(bookmark_id, safe='')}"
    added = False
    if status == 200 and note and note not in (bookmark.get("note") or ""):
        had = (bookmark.get("note") or "").rstrip()
        _call(karakeep, "PATCH", path, {"note": f"{had}\n\n{note}" if had else note})
        added = True
    tags = payload.get("tags") or []
    if tags:
        _call(karakeep, "POST", f"{path}/tags", {"tags": [{"tagName": t} for t in tags]})
    tagged = f", tagged {', '.join(tags)}" if tags else ""
    if status != 200:
        done = f"Saved in Karakeep{tagged}"
    else:
        done = "Already in Karakeep" + ("; added your note to it" if added else "") + tagged
    return {"done": done, "saved": True, "id": bookmark_id}


def search(karakeep, payload):
    asked = {"q": payload["query"], "limit": payload.get("limit", LIMIT_DEFAULT),
             "includeContent": "false"}  # fmt: skip
    found = _bookmarks(_call(karakeep, "GET", f"/bookmarks/search?{_query(asked)}"))
    if not found:
        return {"done": f"Karakeep holds no bookmark matching {payload['query']}", "bookmarks": []}
    count = "one bookmark" if len(found) == 1 else f"{len(found)} bookmarks"
    return {"done": f"Found {count} in Karakeep", "bookmarks": found}


def recent(karakeep, payload):
    asked = {"sortOrder": "desc", "limit": payload.get("limit", LIMIT_DEFAULT),
             "includeContent": "false"}  # fmt: skip
    if "archived" in payload:
        asked["archived"] = "true" if payload["archived"] else "false"
    found = _bookmarks(_call(karakeep, "GET", f"/bookmarks?{_query(asked)}"))
    if not found:
        said = {None: "Karakeep holds no bookmark yet", True: "Karakeep holds no archived bookmark",
                False: "Every bookmark in Karakeep is archived"}[payload.get("archived")]  # fmt: skip
        return {"done": said, "bookmarks": []}
    count = "one" if len(found) == 1 else len(found)
    return {"done": f"Read the last {count} saved in Karakeep", "bookmarks": found}


def read(karakeep, payload):
    path = f"/bookmarks/{urllib.parse.quote(payload['id'], safe='')}"
    try:
        bookmark = _call(karakeep, "GET", f"{path}?includeContent=false")
    except NotFound:
        return {"done": f"Karakeep has no bookmark {payload['id']}", "found": False}
    shown = _shown(bookmark)
    try:
        asked = _query({"format": "text", "maxChars": READ_MAX})
        chunk = _call(karakeep, "GET", f"{path}/content?{asked}")
        text = chunk.get("content") if isinstance(chunk, dict) else None
        cut = isinstance(chunk, dict) and chunk.get("truncated") is True
    except NotFound:  # a Karakeep from before /content: the bookmark's own text
        whole = _own_text(_call(karakeep, "GET", f"{path}?includeContent=true"))
        text, cut = whole[:READ_MAX], len(whole) > READ_MAX
    text = text if isinstance(text, str) else ""
    if text.strip():
        said = f"Read {shown['title']} in Karakeep"
    else:
        said = f"Karakeep holds no text of {shown['title']} yet"
    return {"done": said, "found": True, "id": shown["id"], "title": shown["title"],
            "url": shown.get("url"), "text": text, "cut": cut}  # fmt: skip


# --- the curator (PLG.43) ---


def curate(ctx, trigger, payload):
    if trigger["type"] == "cron" or trigger["id"] == SUGGEST:
        candidates_for_prompt = candidates(ctx, trigger)
        if candidates_for_prompt is not None:
            # the prompt stores the picks; draw them here once it is done (and again as a backup)
            ctx.run_later("draw-after-suggest-1", {"draw": True}, in_seconds=90)
            ctx.run_later("draw-after-suggest-2", {"draw": True}, in_seconds=300)
        return candidates_for_prompt
    bookmark_id = payload.get("id")
    if not isinstance(bookmark_id, str) or not BOOKMARK_ID.fullmatch(bookmark_id):
        return None  # not a press on one of our cards: nothing to do
    act = {"open": open_note, "mark-read": mark_read, "not-interested": not_interested}
    return act[trigger["id"]](ctx, bookmark_id)


def candidates(ctx, trigger):
    """What ``prompt.md`` chooses from: ``{bookmarks, recent_notes}``, or ``None`` (no model run)
    when nothing unread is left to suggest; asked from the bar, the card then says so."""
    asked = {"archived": "false", "sortOrder": "desc", "limit": UNREAD_READ,
             "includeContent": "false"}  # fmt: skip
    page = _call(_karakeep(ctx), "GET", f"/bookmarks?{_query(asked)}")
    rows = page.get("bookmarks") if isinstance(page, dict) else None
    if not isinstance(rows, list):
        raise KarakeepError("Karakeep answered a list with something unexpected")
    skip = _read_ids(ctx) | _recently_suggested(ctx) | _in_backoff(ctx)
    found = []
    for row in rows:
        fresh = isinstance(row, dict) and isinstance(row.get("id"), str)
        if fresh and row["id"] not in skip and not _tagged_read(row):
            found.append(_candidate(row))
        if len(found) == CANDIDATES_MAX:
            break
    if not found:
        if trigger["type"] == "action":
            ctx.publish_surface("glance", _card([], "Nothing unread in Karakeep to suggest"),
                                surface_id=SURFACE)  # fmt: skip
        return None
    notes = [o for o in reversed(ctx.list_objects(limit=60)) if o["kind"] == "note"]
    mine = [o for o in notes if o["created_by"] == "human"][:NOTES_MAX]
    recent = [{"id": o["id"], "title": o["title"], "updated": (o["updated_at"] or "")[:10]}
              for o in mine]  # fmt: skip
    return {"bookmarks": found, "recent_notes": recent}


def _candidate(bookmark):
    shown = _shown(bookmark)
    content = bookmark.get("content") if isinstance(bookmark.get("content"), dict) else {}
    excerpt = bookmark.get("summary") or content.get("description") or ""
    if isinstance(excerpt, str) and excerpt.strip():
        shown["excerpt"] = " ".join(excerpt.split())[:EXCERPT_MAX]
    host = urllib.parse.urlsplit(shown.get("url") or "").hostname or ""
    saved = _date(shown.get("saved"))
    parts = [host.removeprefix("www."), f"saved {saved.day} {saved:%b}" if saved else ""]
    shown["context"] = " · ".join(p for p in parts if p)
    shown.pop("archived", None)
    return shown


def _date(text):
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def _records(ctx, collection, newer_than=None):
    """This plugin's ``collection`` rows, newest first, stopping at ``newer_than``."""
    after = None
    while True:
        page = ctx.query_page(collection, after=after, limit=200)
        for row in page["records"]:
            if newer_than is not None and _date(row.updated_at) < newer_than:
                return
            yield row
        if not page["has_more"]:
            return
        after = page["next_after"]


def _read_ids(ctx):
    """Bookmarks the owner marked read (permanently out of suggestions)."""
    return {r.data["bookmark_id"] for r in _records(ctx, "acted")
            if r.data.get("choice") == "read"}  # fmt: skip


def _backoff_days(strikes):
    return min(BACKOFF_BASE_DAYS * 2 ** max(strikes - 1, 0), BACKOFF_MAX_DAYS)


def _backoffs(ctx):
    """bookmark_id -> (strikes, last press at) for Not interested, including legacy
    ``acted``/not_interested rows written before the backoff collection existed."""
    state = {}
    for row in _records(ctx, "not_interested"):
        bid = row.data.get("bookmark_id")
        strikes = row.data.get("strikes")
        if isinstance(bid, str) and isinstance(strikes, int) and strikes > 0:
            state[bid] = (strikes, _date(row.updated_at))
    for row in _records(ctx, "acted"):
        bid = row.data.get("bookmark_id")
        if row.data.get("choice") != "not_interested" or bid in state:
            continue
        state[bid] = (1, _date(row.updated_at))
    return state


def _in_backoff(ctx):
    """Bookmarks still cooling down after Not interested (exponential backoff by presses)."""
    hidden = set()
    for bid, (strikes, since) in _backoffs(ctx).items():
        if since is not None and ctx.at < since + timedelta(days=_backoff_days(strikes)):
            hidden.add(bid)
    return hidden


def _tagged_read(bookmark):
    """Whether the bookmark carries the ``read`` tag in Karakeep (mark-read puts it there)."""
    tags = bookmark.get("tags") if isinstance(bookmark, dict) else None
    names = [t.get("name") for t in tags or [] if isinstance(t, dict)]
    return any(isinstance(n, str) and n.strip().lower() == READ_TAG for n in names)


def _recently_suggested(ctx):
    since = ctx.at - timedelta(days=QUIET_DAYS)
    return {r.data["bookmark_id"] for r in _records(ctx, "suggested", since)}


def _batches(rows):
    """Suggested rows grouped into runs (gaps wider than :data:`BATCH`), oldest run first."""
    batches = []
    for row in sorted(rows, key=lambda r: _date(r.updated_at)):
        when = _date(row.updated_at)
        if not batches or when - _date(batches[-1][-1].updated_at) > BATCH:
            batches.append([row])
        else:
            batches[-1].append(row)
    return batches


def _picks(ctx):
    """Pending suggested picks, oldest first: a new suggestion run adds its picks beside the
    card's pending ones, while older superseded runs stay out and read/backoff ones are dropped."""
    rows = list(_records(ctx, "suggested", ctx.at - timedelta(days=QUIET_DAYS)))
    if not rows:
        return []
    by_id = {}
    for row in sorted(rows, key=lambda r: _date(r.updated_at)):  # oldest first
        bid = row.data.get("bookmark_id")
        if isinstance(bid, str):
            by_id[bid] = row.data
    batches = _batches(rows)
    stored = list(_records(ctx, "pending"))
    if stored:
        ids = [b for b in (stored[0].data.get("bookmark_ids") or []) if isinstance(b, str)]
    else:
        # first draw of this version: the card's previous run and any newer run both count
        ids = []
        for batch in batches[-2:]:
            for row in batch:
                bid = row.data.get("bookmark_id")
                if isinstance(bid, str) and bid not in ids:
                    ids.append(bid)
    for row in (batches[-1] if batches else []):
        bid = row.data.get("bookmark_id")
        if isinstance(bid, str) and bid not in ids:
            ids.append(bid)
    hide = _read_ids(ctx) | _in_backoff(ctx)
    ids = [bid for bid in ids if bid in by_id and bid not in hide][-PENDING_MAX:]
    if not stored or ids != list(stored[0].data.get("bookmark_ids") or []):
        ctx.put_record("pending", {"bookmark_ids": ids}, record_id="karakeep:pending")
    return [by_id[bid] for bid in ids]


def _name(title):
    """A page's title without what its site adds to it: ``Post | Site`` and GitHub's description."""
    repo = re.match(r"GitHub - ([^:]+):", title)
    return repo[1] if repo else title.rsplit(" | ", 1)[0].strip() or title


def _card(picks, done=None, base=None):
    """The Home card: one List, a row per pick drawn as Feeds draws its rows (WEB.167): its title
    opens the bookmark in Karakeep, one quiet line says why it was picked, where
    it is from and when it was saved, and the other ways to answer (as a note, read, not interested) stand behind the
    row's "more" button; or, with no picks, the line ``done`` with a way to ask for more."""
    if not picks:
        more = {"event": {"name": f"karakeep.{SUGGEST}"}}
        return [{"id": "root", "component": "GlanceCard", "title": done,
                 "actions": [{"label": "Suggest more", "action": more}]}]  # fmt: skip
    rows = []
    for pick in picks:
        row = {"title": _name(pick["title"])}
        address = _preview(base, pick["bookmark_id"]) if base else pick.get("url")
        if isinstance(address, str) and address.startswith(("http://", "https://")):
            row["address"] = address
        row["caption"] = " · ".join(p for p in (pick["why"], pick.get("context")) if p)
        row["actions"] = [
            {"label": label, "action": {"event": {"name": f"karakeep.{action}",
                                                   "context": {"id": pick["bookmark_id"]}}}}
            for label, action in (("Open as a note", "open"), ("Mark as read", "mark-read"),
                                  ("Not interested", "not-interested"))
        ]  # fmt: skip
        rows.append(row)
    return [{"id": "root", "component": "Column", "children": ["picks"]},
            {"id": "picks", "component": "List", "showFirst": 8, "items": rows}]  # fmt: skip


def _preview(base, bookmark_id):
    return f"{base}/dashboard/preview/{urllib.parse.quote(bookmark_id, safe='')}"


def draw(ctx):
    """Draw the Home card from the picks ``prompt.md`` stored (collection ``suggested``), less
    what the owner marked read or has cooling down: on the :data:`PUBLISH` cron and after every
    press."""
    left = _picks(ctx)
    if not left:
        ctx.remove_surface(SURFACE)
        return
    ctx.publish_surface("glance", _card(left, base=_base(ctx)), surface_id=SURFACE)


def _act(ctx, bookmark_id, choice):
    ctx.put_record("acted", {"bookmark_id": bookmark_id, "choice": choice},
                   record_id=f"karakeep:acted:{bookmark_id}")  # fmt: skip
    draw(ctx)


def open_note(ctx, bookmark_id):
    """``{"open": <note>}``: the note of this bookmark, made the first time (its link card, then
    why it was suggested), so the owner reads from GlueOS and can write about it there."""
    for row in _records(ctx, "opened"):
        if row.data["bookmark_id"] == bookmark_id:
            note = ctx.get_object(row.data["object_id"])
            if note is not None and not note.get("archived_at"):
                try:
                    sync_highlights(ctx, bookmark_id, note["id"])
                    sync_head(ctx, bookmark_id, note["id"])
                except KarakeepError:
                    pass  # the note opens even when Karakeep cannot be reached right now
                return {"open": note["id"]}
    path = f"/bookmarks/{urllib.parse.quote(bookmark_id, safe='')}?includeContent=false"
    try:
        bookmark = _call(_karakeep(ctx), "GET", path)
    except NotFound:
        _act(ctx, bookmark_id, "read")  # gone from Karakeep: take it off the card for good
        return {"done": "That bookmark is no longer in Karakeep"}
    shown = _shown(bookmark)
    url = shown.get("url")
    if not (isinstance(url, str) and url.startswith(("http://", "https://")) and len(url) <= 2048):
        url = f"{_base(ctx)}/dashboard/preview/{urllib.parse.quote(bookmark_id, safe='')}"
    title = shown["title"][:300]
    content = bookmark.get("content") if isinstance(bookmark.get("content"), dict) else {}
    card = {"type": "link_card", "url": _preview(_base(ctx), bookmark_id), "title": title}
    if isinstance(content.get("description"), str) and content["description"].strip():
        card["description"] = content["description"][:1000]
    blocks = [card]
    why = next((p["why"] for p in _picks(ctx) if p["bookmark_id"] == bookmark_id), None)
    if why:
        blocks.append({"type": "markdown", "text": f"Suggested because: {why}"})
    highlights = _highlights_markdown(_highlights(ctx, bookmark_id))
    if highlights:
        blocks.append({"id": "highlights", "type": "markdown", "text": highlights})
    note = ctx.create_object("note", title=title, blocks={"version": 1, "blocks": blocks})
    ctx.put_record("opened", {"bookmark_id": bookmark_id, "object_id": note["id"]},
                   record_id=f"karakeep:opened:{bookmark_id}")  # fmt: skip
    _publish_head(ctx, bookmark, note["id"])
    return {"open": note["id"]}


def _highlights_markdown(highlights):
    """The Highlights section for these Karakeep highlights, or ``None`` when there is none."""
    lines = ["## Highlights"]
    for h in highlights:
        text = " ".join(str(h.get("text") or "").split())
        note = " ".join(str(h.get("note") or "").split())
        if not text and not note:
            continue
        line = f"> {text}" if text else ""
        if note:
            line = f"{line} ({note})" if line else f"> {note}"
        lines.append(line)
    return "\n\n".join(lines) if len(lines) > 1 else None


def _is_highlights_block(block):
    if not isinstance(block, dict):
        return False
    if block.get("id") == "highlights":
        return True
    text = block.get("text")
    if block.get("type") != "markdown" or not isinstance(text, str):
        return False
    first = next((line.strip() for line in text.lstrip().splitlines() if line.strip()), "")
    return first == "## Highlights"


def sync_highlights(ctx, bookmark_id, note_id):
    """Keep the Highlights section of a bookmark's note in step with Karakeep; leaves every other
    block (including what the owner wrote in the note) as it is."""
    note = ctx.get_object(note_id)
    if note is None or note.get("archived_at"):
        return False
    doc = note.get("blocks")
    if not isinstance(doc, dict) or not isinstance(doc.get("blocks"), list):
        return False
    current = doc["blocks"]
    wanted = _highlights_markdown(_highlights(ctx, bookmark_id))
    updated, found = [], False
    for block in current:
        if not _is_highlights_block(block):
            updated.append(block)
            continue
        if found or not wanted:
            continue  # a duplicate or a section Karakeep no longer has
        replacement = dict(block)
        replacement.setdefault("id", "highlights")
        replacement["type"] = "markdown"
        replacement["text"] = wanted
        updated.append(replacement)
        found = True
    if not found and wanted:
        updated.append({"id": "highlights", "type": "markdown", "text": wanted})
    if updated == current:
        return False
    new_doc = dict(doc)
    new_doc["blocks"] = updated
    ctx.update_blocks(note_id, new_doc, expected_updated_at=note["updated_at"])
    return True


def sync_all_highlights(ctx):
    """Sync every note opened from a bookmark; one bookmark Karakeep cannot answer for does not
    stop the others."""
    for row in _records(ctx, "opened"):
        try:
            sync_highlights(ctx, row.data["bookmark_id"], row.data["object_id"])
        except KarakeepError:
            continue


def _head_card(ctx, bookmark):
    """The live card at the top of an opened note's details, under the note's own title: the page
    and the bookmark in Karakeep, each a link, one quiet line with the day it was saved and its
    first tags, and the owner's note in Karakeep."""
    shown = _shown(bookmark)
    url = shown.get("url") or ""
    host = (urllib.parse.urlsplit(url).hostname or "").removeprefix("www.")
    saved = _date(shown.get("saved"))
    links = [_link("Karakeep", _preview(_base(ctx), shown["id"]))]
    if host and url.startswith(("http://", "https://")) and len(url) <= 2048:
        links.insert(0, _link(host, url))
    quiet = [
        f"Saved {saved.day} {saved:%b %Y}" if saved else "",
        *shown["tags"][:HEAD_TAGS],
        "Archived" if shown["archived"] else "",
    ]
    lines = [
        {"id": "links", "component": "Text", "text": " · ".join(links)},
        {
            "id": "quiet",
            "component": "Text",
            "variant": "caption",
            "tone": "muted",
            "text": " · ".join(q for q in quiet if q),
        },
        {
            "id": "note",
            "component": "Text",
            "text": " ".join((shown.get("note") or "").split())[:300],
        },
    ]
    lines = [line for line in lines if line["text"]]
    root = {"id": "root", "component": "Column", "children": [line["id"] for line in lines]}
    return [{**root, "gap": "tight"}, *lines]


def _link(words, address):
    return f"[{words}]({address.replace('(', '%28').replace(')', '%29')})"


def _head_id(note_id):
    return f"plugin:{ID}:object.head:{note_id}"


def _publish_head(ctx, bookmark, note_id):
    """Put the bookmark's live card at the top of this note's details; leave it alone when
    another plugin holds the place."""
    try:
        ctx.publish_surface(
            HEAD_SLOT,
            _head_card(ctx, bookmark),
            surface_id=_head_id(note_id),
            target_object_id=note_id,
        )
    except ctx.HeadTaken:
        return False
    return True


def _remove_head(ctx, note_id):
    try:
        ctx.remove_surface(_head_id(note_id))
    except ctx.ToolError:
        pass


def sync_head(ctx, bookmark_id, note_id, bookmark=None):
    """Keep one opened note's head card true to Karakeep; remove it once the note is gone."""
    note = ctx.get_object(note_id)
    if note is None or note.get("archived_at"):
        _remove_head(ctx, note_id)
        return False
    if bookmark is None:
        path = f"/bookmarks/{urllib.parse.quote(bookmark_id, safe='')}?includeContent=false"
        bookmark = _call(_karakeep(ctx), "GET", path)
    return _publish_head(ctx, bookmark, note_id)


def sync_all_heads(ctx):
    """Refresh every opened note's head card; a bookmark Karakeep cannot answer for is left as
    it is, and one it no longer holds loses the card."""
    for row in _records(ctx, "opened"):
        bookmark_id, note_id = row.data["bookmark_id"], row.data["object_id"]
        try:
            sync_head(ctx, bookmark_id, note_id)
        except NotFound:
            _remove_head(ctx, note_id)
        except KarakeepError:
            continue


def refresh_head(ctx, bookmark_id):
    """Redraw the head card of notes opened from this bookmark after a change in Karakeep."""
    ids = [r.data["object_id"] for r in _records(ctx, "opened")
           if r.data["bookmark_id"] == bookmark_id]  # fmt: skip
    if not ids:
        return
    path = f"/bookmarks/{urllib.parse.quote(bookmark_id, safe='')}?includeContent=false"
    try:
        bookmark = _call(_karakeep(ctx), "GET", path)
    except KarakeepError:
        return
    for note_id in ids:
        sync_head(ctx, bookmark_id, note_id, bookmark=bookmark)


def _highlights(ctx, bookmark_id):
    """The highlights the owner added to this bookmark in Karakeep, in reading order."""
    path = f"/bookmarks/{urllib.parse.quote(bookmark_id, safe='')}/highlights"
    try:
        answer = _call(_karakeep(ctx), "GET", path)
    except NotFound:
        return []  # a Karakeep from before the highlights endpoint
    rows = answer.get("highlights") if isinstance(answer, dict) else None
    if not isinstance(rows, list):
        return []
    found = [h for h in rows if isinstance(h, dict)]
    return sorted(found, key=lambda h: h.get("startOffset") or 0)


def mark_read(ctx, bookmark_id):
    if ctx.gate(CLASS).verdict == "deny":  # a press is the owner's say-so: only "never" stops it
        return {"done": "Didn't mark it read: Karakeep write is turned off in Autonomy"}
    path = f"/bookmarks/{urllib.parse.quote(bookmark_id, safe='')}"
    try:
        _call(_karakeep(ctx), "POST", f"{path}/tags", {"tags": [{"tagName": READ_TAG}]})
    except NotFound:
        pass  # gone from Karakeep: nothing left to tag
    _act(ctx, bookmark_id, "read")
    refresh_head(ctx, bookmark_id)
    return {"done": f"Tagged {READ_TAG} in Karakeep"}


def not_interested(ctx, bookmark_id):
    """Deprioritize with an exponential backoff; leaves Karakeep untouched (no archive, no tag)."""
    previous = _backoffs(ctx).get(bookmark_id)
    strikes = (previous[0] if previous else 0) + 1
    ctx.put_record(
        "not_interested",
        {"bookmark_id": bookmark_id, "strikes": strikes},
        record_id=f"karakeep:not-interested:{bookmark_id}",
    )
    draw(ctx)
    days = _backoff_days(strikes)
    return {"done": f"Not interested: out of suggestions for {days} days"}


def _id(bookmark):
    if not isinstance(bookmark, dict) or not isinstance(bookmark.get("id"), str):
        raise KarakeepError("Karakeep answered a bookmark with something unexpected")
    return bookmark["id"]


def _bookmarks(page):
    rows = page.get("bookmarks") if isinstance(page, dict) else None
    if not isinstance(rows, list):
        raise KarakeepError("Karakeep answered a list with something unexpected")
    return [_shown(row) for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]


def _shown(bookmark):
    """``{id, title, url, saved, archived, tags}`` and ``note`` when there is one."""
    _id(bookmark)
    content = bookmark.get("content") if isinstance(bookmark.get("content"), dict) else {}
    url = content.get("url") or content.get("sourceUrl")
    title = bookmark.get("title") or content.get("title") or content.get("fileName") or url
    tags = [t["name"] for t in bookmark.get("tags") or [] if isinstance(t, dict) and t.get("name")]
    shown = {"id": bookmark["id"], "title": title or "an untitled bookmark", "url": url,
             "saved": str(bookmark.get("createdAt") or "")[:10] or None,
             "archived": bookmark.get("archived") is True, "tags": tags,
             "note": bookmark.get("note") or None}  # fmt: skip
    return {key: value for key, value in shown.items() if value is not None}


def _own_text(bookmark):
    content = bookmark.get("content") if isinstance(bookmark, dict) else None
    if not isinstance(content, dict):
        return ""
    if content.get("type") == "link" and isinstance(content.get("htmlContent"), str):
        words = _Words()
        words.feed(content["htmlContent"])
        return "\n".join(line for line in "".join(words.parts).splitlines() if line.strip())
    text = content.get("text") if content.get("type") == "text" else content.get("content")
    return text if isinstance(text, str) else ""


class _Words(HTMLParser):
    """A page's text without its markup, scripts or styles; one line per block."""

    BLOCKS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "pre", "blockquote"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _query(asked):
    return urllib.parse.urlencode(asked)


def _call(karakeep, method, path, body=None, status=False, timeout=TIMEOUT_SECONDS):
    base, key = karakeep
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            code, raw = response.status, response.read(MAX_BYTES)
    except urllib.error.HTTPError as error:
        if error.code == 403 and error.headers and error.headers.get("X-Gluos-Refused"):
            raise Fenced(
                "Gluos kept the plugin from Karakeep: allow your network on the plugin's page"
            ) from None
        if error.code in (401, 403):
            raise KeyRefused(
                "Karakeep refused the API key in this connector's settings"
            ) from None
        if error.code == 404:
            raise NotFound(
                "Karakeep found nothing there; check the address in the settings"
            ) from None
        if error.code == 429:
            raise KarakeepError("Karakeep asked to wait: too many requests") from None
        raise KarakeepError(f"Karakeep answered {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise Unreachable(
            "Karakeep could not be reached at the address in the settings"
        ) from None
    try:
        answer = json.loads(raw)
    except ValueError:
        raise Unreachable("Karakeep answered with something that is not JSON") from None
    return (code, answer) if status else answer


# --- the settings page's check ---

NO_ADDRESS = "Write the address where you open Karakeep, such as http://192.168.1.20:3000."
NO_KEY = "Write an API key of Karakeep. It is made in Karakeep under Settings › API Keys."
KEY_REFUSED = (
    "Karakeep doesn't take this key. Make a new one in Karakeep under Settings › API Keys."
)
FENCED = "Gluos keeps it from your network: allow it on this page"
NOTHING = (
    "Nothing answers at this address, or it isn't Karakeep. Check the address you open it at and"
    " that it is running. If Gluos runs in Docker, localhost isn't your computer."
)


def check(ctx):
    """The settings page's check (PST.13): one part, the ``karakeep`` group's, from one cheap
    call (``GET /users/me``, who the key is) with a short timeout; a problem under the setting at
    fault. Reads only, and its words never carry the key or the address."""
    part = {"id": "karakeep", "title": "Karakeep", "ok": False}
    if not str(ctx.config.get("base_url") or "").strip():
        return {"parts": [{**part, "says": "No address"}],
                "problems": [{"key": "base_url", "message": NO_ADDRESS}]}  # fmt: skip
    if not str(ctx.config.get("api_key") or "").strip():
        return {"parts": [{**part, "says": "No key"}],
                "problems": [{"key": "api_key", "message": NO_KEY}]}  # fmt: skip
    try:
        me = _call(_karakeep(ctx), "GET", "/users/me", timeout=CHECK_TIMEOUT)
        if not isinstance(me, dict) or not isinstance(me.get("id"), str):
            raise Unreachable("Karakeep answered with something unexpected")
    except KeyRefused:
        return {"parts": [{**part, "says": "It doesn't take the key"}],
                "problems": [{"key": "api_key", "message": KEY_REFUSED}]}  # fmt: skip
    except (Unreachable, NotFound):  # no answer, not JSON, no /users/me: not Karakeep
        return {"parts": [{**part, "says": "Nothing answers"}],
                "problems": [{"key": "base_url", "message": NOTHING}]}  # fmt: skip
    except Fenced:
        return {"parts": [{**part, "says": FENCED}]}
    except KarakeepError:  # busy or failing: no setting is at fault
        return {"parts": [{**part, "says": "It answers with an error: try again in a while"}]}
    name = next((" ".join(me[k].split()) for k in ("name", "email")
                 if isinstance(me.get(k), str) and me[k].strip()), "")  # fmt: skip
    says = f"Connected as {name[:80]}" if name else "Connected"
    return {"parts": [{**part, "ok": True, "says": says}]}
