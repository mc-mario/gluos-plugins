"""Four assistant tools on the owner's Karakeep (karakeep-app/karakeep, a self-hosted bookmark and
read-later app): ``save_link`` keeps a link with the owner's note and tags, ``search`` finds
bookmarks, ``recent`` lists the latest ones, ``read`` returns the text Karakeep stored of one.
No model calls.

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

Only ``save_link`` changes anything, so only it asks ``ctx.gate`` for ``karakeep_write``, before
any request. A failure only the owner can fix (address, key, Karakeep down) raises, in plain words
and never with the key in them.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

CLASS = "karakeep_write"
READS = ("search", "recent", "read")  # anything else changes Karakeep, so it asks the gate first
LIMIT_DEFAULT = 10
READ_MAX = 20_000
TIMEOUT_SECONDS = 10
MAX_BYTES = 8_000_000  # a bookmark with its crawled page can be a few MB


class KarakeepError(Exception):
    """Karakeep could not be reached or refused the request; the message is in plain words."""


class NotFound(KarakeepError):
    pass


def handle(ctx, trigger, payload):
    tool = trigger["name"]
    if tool not in READS:
        verdict = ctx.gate(CLASS).verdict
        if verdict != "allow":
            why = "is turned off" if verdict == "deny" else "asks first"
            return {"done": f"Didn't save the link in Karakeep: Karakeep write {why} in Autonomy",
                    "saved": False}  # fmt: skip
    base = ctx.config["base_url"].rstrip("/").removesuffix("/api/v1")
    karakeep = (base + "/api/v1", ctx.config["api_key"])
    return {"save_link": save_link, "search": search, "recent": recent, "read": read}[tool](
        karakeep, payload
    )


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


def _call(karakeep, method, path, body=None, status=False):
    base, key = karakeep
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            code, raw = response.status, response.read(MAX_BYTES)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise KarakeepError(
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
        raise KarakeepError(
            "Karakeep could not be reached at the address in the settings"
        ) from None
    try:
        answer = json.loads(raw)
    except ValueError:
        raise KarakeepError("Karakeep answered with something that is not JSON") from None
    return (code, answer) if status else answer
