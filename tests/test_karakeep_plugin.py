"""PLG.37: plugins/karakeep gives the assistant ``karakeep__save_link``, which keeps a link with
the owner's note and tags in their Karakeep, and three tools that only read it:
``karakeep__search``, ``karakeep__recent`` and ``karakeep__read``. A capture that is a link ends
with a *Saved in Karakeep* line on the note.

The repo's real plugin, database, runtime and stdio MCP ``handle``; the capture run uses the fake
harness of ``test_capture_run`` (the model). Only the HTTP edge is faked
(``urllib.request.urlopen``), with bodies shaped as Karakeep's official OpenAPI spec
(``packages/open-api/karakeep-openapi-spec.json``: ``Bookmark``, ``PaginatedBookmarks``,
``BookmarkReadableContent``, ``Error``, 401 as ``text/plain``). Links and texts are made up.
"""

import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from glueos import db
from glueos.domain import autonomy, capture, cmd
from glueos.mcp_tools import Scope, list_tools, stdio
from glueos.plugins import registry
from glueos.policy import Policy
from tests.test_capture_run import FakeHarness, ingest, lines_of, texts

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, SAVE, CLASS = "karakeep", "karakeep__save_link", "karakeep_write"
SEARCH, RECENT, READ = "karakeep__search", "karakeep__recent", "karakeep__read"
BASE, KEY = "https://karakeep.example", "ak2_karakeep-secret-key-123"
API = "/api/v1"
Setter = Callable[[autonomy.Tier], None]


class Answer(io.BytesIO):
    def __init__(self, status: int, body: Any) -> None:
        super().__init__(json.dumps(body).encode())
        self.status = status


def bookmark(n: int, url: str, title: str | None = None, note: str | None = None,
             archived: bool = False, html: str | None = None) -> dict[str, Any]:  # fmt: skip
    """A link ``Bookmark`` as Karakeep answers it, saved on the ``n``th of December."""
    content = {"type": "link", "url": url, "title": title, "description": None,
               "imageUrl": None, "favicon": None, "htmlContent": html, "crawlStatus": "success",
               "crawledAt": f"2026-12-{n:02d}T10:00:05.000Z", "author": None}  # fmt: skip
    return {
        "id": f"bm{n:02d}", "createdAt": f"2026-12-{n:02d}T10:00:00.000Z", "modifiedAt": None,
        "title": None, "archived": archived, "favourited": False, "taggingStatus": "pending",
        "summarizationStatus": None, "embeddingStatus": None, "note": note, "summary": None,
        "source": "api", "userId": "u1", "tags": [], "content": content, "assets": [],
    }  # fmt: skip


class Karakeep:
    """Answers like Karakeep from ``held`` (its bookmarks, by id). ``refuse`` is a status for all
    requests, ``down`` makes it unreachable, ``old`` is a Karakeep without ``/content``."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, Any]] = {}
        self.refuse: int | None = None
        self.down = False
        self.old = False
        self.calls: list[urllib.request.Request] = []

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> Answer:
        self.calls.append(request)
        if self.down:
            raise urllib.error.URLError("connection refused")
        if self.refuse == 401:
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", Message(),
                                         io.BytesIO(b"Unauthorized"))  # fmt: skip
        parts = urlsplit(request.full_url)
        assert parts.path.startswith(API + "/bookmarks")
        path, query = parts.path.removeprefix(API).split("/")[2:], parse_qs(parts.query)
        method = request.get_method()
        sent = json.loads(request.data) if isinstance(request.data, bytes) else None
        if path == [] and method == "POST":
            assert sent is not None
            for found in self.held.values():
                if found["content"]["url"] == sent["url"]:
                    return Answer(200, found)
            made = bookmark(len(self.held) + 20, sent["url"], note=sent.get("note"))
            self.held[made["id"]] = made
            return Answer(201, made)
        if path in ([], ["search"]):
            rows = sorted(self.held.values(), key=lambda b: b["createdAt"], reverse=True)
            if "q" in query:
                words = query["q"][0].casefold()
                rows = [b for b in rows if words in json.dumps(b).casefold()]
            if "archived" in query:
                rows = [b for b in rows if str(b["archived"]).lower() == query["archived"][0]]
            rows = rows[: int(query["limit"][0])]
            return Answer(200, {"bookmarks": [self.light(b) for b in rows], "nextCursor": None})
        found = self.held.get(path[0])
        if found is None or (path[1:] == ["content"] and self.old):
            error = {"code": "NOT_FOUND", "message": "Bookmark not found"}
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(),
                                         io.BytesIO(json.dumps(error).encode()))  # fmt: skip
        if path[1:] == ["tags"]:
            assert sent is not None
            names = [t["tagName"] for t in sent["tags"]]
            found["tags"] += [{"id": f"t-{n}", "name": n, "attachedBy": "human"} for n in names]
            return Answer(200, {"attached": [f"t-{n}" for n in names]})
        if method == "PATCH":
            assert sent is not None
            found.update(sent)
            return Answer(200, found)
        if path[1:] == ["content"]:
            text = "Pears keep longer in the cold.\n" * 1000
            cap = int(query["maxChars"][0])
            return Answer(200, {
                "bookmarkId": found["id"], "bookmarkType": "link", "format": query["format"][0],
                "content": text[:cap], "contentVersion": "v1",
                "range": {"start": 0, "end": min(cap, len(text)), "total": len(text)},
                "nextCursor": "c1" if cap < len(text) else None, "truncated": cap < len(text),
            })  # fmt: skip
        whole = query.get("includeContent") == ["true"]
        return Answer(200, found if whole else self.light(found))

    @staticmethod
    def light(found: dict[str, Any]) -> dict[str, Any]:
        """``includeContent=false``: the content without its HTML."""
        return {**found, "content": {**found["content"], "htmlContent": None}}

    def asked(self) -> list[str]:
        return [
            f"{c.get_method()} {urlsplit(c.full_url).path.removeprefix(API)}" for c in self.calls
        ]

    def sent(self) -> list[Any]:
        return [json.loads(c.data) for c in self.calls if isinstance(c.data, bytes)]


@pytest.fixture
def karakeep(monkeypatch: pytest.MonkeyPatch) -> Karakeep:
    fake = Karakeep()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def tier(conn: sqlite3.Connection, karakeep: Karakeep, monkeypatch: pytest.MonkeyPatch) -> Setter:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE + "/", "api_key": KEY})

    def set_tier(value: autonomy.Tier) -> None:
        autonomy.set_tier(conn, CLASS, value, Policy())

    set_tier("auto")
    return set_tier


def call(conn: sqlite3.Connection, tool: str = SAVE, **args: Any) -> tuple[bool, Any]:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return answer["result"]["isError"], (text if answer["result"]["isError"] else json.loads(text))


URL = "https://pears.example/keeping"


def test_saves_a_link_with_the_owners_note_and_tags(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    answer = call(conn, url=URL, note="Read before winter", tags=["garden", "food"])
    assert answer == (False, {"done": "Saved in Karakeep, tagged garden, food", "saved": True,
                              "id": "bm20"})  # fmt: skip
    assert karakeep.asked() == ["POST /bookmarks", "POST /bookmarks/bm20/tags"]
    assert karakeep.sent() == [
        {"type": "link", "url": URL, "source": "api", "note": "Read before winter"},
        {"tags": [{"tagName": "garden"}, {"tagName": "food"}]},
    ]
    assert all(c.get_header("Authorization") == f"Bearer {KEY}" for c in karakeep.calls)
    assert karakeep.calls[0].full_url == f"{BASE}/api/v1/bookmarks"
    assert call(conn, url="https://plums.example")[1]["done"] == "Saved in Karakeep"
    assert karakeep.sent()[-1] == {"type": "link", "url": "https://plums.example", "source": "api"}


def test_a_link_already_saved_is_not_saved_twice_and_gets_the_note_once(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    karakeep.held["bm03"] = bookmark(3, URL, note="From the market")
    assert call(conn, url=URL)[1] == {"done": "Already in Karakeep", "saved": True, "id": "bm03"}
    said = call(conn, url=URL, note="Try the cold room", tags=["garden"])[1]
    assert said["done"] == "Already in Karakeep; added your note to it, tagged garden"
    assert karakeep.held["bm03"]["note"] == "From the market\n\nTry the cold room"
    assert call(conn, url=URL, note="Try the cold room")[1]["done"] == "Already in Karakeep"
    assert karakeep.asked().count("PATCH /bookmarks/bm03") == 1
    assert len(karakeep.held) == 1


def test_search_and_recent_list_what_karakeep_holds(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    karakeep.held = {
        "bm01": bookmark(1, URL, title="Keeping pears", note="Cold room"),
        "bm02": bookmark(2, "https://plums.example", archived=True),
        "bm05": bookmark(5, "https://figs.example", title="Figs"),
    }
    karakeep.held["bm01"]["tags"] = [{"id": "t1", "name": "garden", "attachedBy": "ai"}]
    pears = {"id": "bm01", "title": "Keeping pears", "url": URL, "saved": "2026-12-01",
             "archived": False, "tags": ["garden"], "note": "Cold room"}  # fmt: skip
    assert call(conn, SEARCH, query="pears") == (False, {
        "done": "Found one bookmark in Karakeep", "bookmarks": [pears],
    })  # fmt: skip
    assert parse_qs(urlsplit(karakeep.calls[0].full_url).query) == {
        "q": ["pears"], "limit": ["10"], "includeContent": ["false"],
    }  # fmt: skip
    assert call(conn, SEARCH, query="quinces")[1] == {
        "done": "Karakeep holds no bookmark matching quinces", "bookmarks": [],
    }  # fmt: skip
    lately = call(conn, RECENT, limit=2)[1]
    assert lately["done"] == "Read the last 2 saved in Karakeep"
    assert [(b["id"], b["title"]) for b in lately["bookmarks"]] == [
        ("bm05", "Figs"), ("bm02", "https://plums.example"),
    ]  # fmt: skip
    assert parse_qs(urlsplit(karakeep.calls[-1].full_url).query) == {
        "sortOrder": ["desc"], "limit": ["2"], "includeContent": ["false"],
    }  # fmt: skip
    unread = call(conn, RECENT, archived=False)[1]["bookmarks"]
    assert [b["id"] for b in unread] == ["bm05", "bm01"]
    assert parse_qs(urlsplit(karakeep.calls[-1].full_url).query)["archived"] == ["false"]
    assert call(conn, RECENT, limit=31)[0] is True  # more than 30 is not asked of Karakeep
    karakeep.held = {}
    assert call(conn, RECENT, archived=True)[1] == {"done": "Karakeep holds no archived bookmark",
                                                    "bookmarks": []}  # fmt: skip
    assert all(c.get_method() == "GET" for c in karakeep.calls)


def test_read_returns_the_stored_text_capped_and_says_when_there_is_none(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    karakeep.held["bm01"] = bookmark(1, URL, title="Keeping pears")
    said = call(conn, READ, id="bm01")[1]
    assert (said["done"], said["found"], said["title"], said["url"]) == (
        "Read Keeping pears in Karakeep", True, "Keeping pears", URL,
    )  # fmt: skip
    assert said["text"].startswith("Pears keep longer") and len(said["text"]) == 20_000
    assert said["cut"] is True
    assert karakeep.asked() == ["GET /bookmarks/bm01", "GET /bookmarks/bm01/content"]
    assert parse_qs(urlsplit(karakeep.calls[1].full_url).query) == {
        "format": ["text"], "maxChars": ["20000"],
    }  # fmt: skip
    assert call(conn, READ, id="nope")[1] == {"done": "Karakeep has no bookmark nope",
                                              "found": False}  # fmt: skip


def test_read_on_a_karakeep_without_the_content_endpoint_uses_the_crawled_page(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    karakeep.old = True
    page = ("<html><head><style>p{}</style><script>x()</script></head><body><h1>Pears</h1>"
            "<p>Keep them <b>cold</b>.</p><p>Check weekly.</p></body></html>")  # fmt: skip
    karakeep.held["bm01"] = bookmark(1, URL, html=page)
    said = call(conn, READ, id="bm01")[1]
    assert (said["text"], said["cut"]) == ("Pears\nKeep them cold.\nCheck weekly.", False)
    assert said["title"] == URL  # not crawled with a title: the link stands for it
    assert karakeep.asked()[-1] == "GET /bookmarks/bm01"
    assert parse_qs(urlsplit(karakeep.calls[-1].full_url).query)["includeContent"] == ["true"]
    karakeep.held["bm02"] = bookmark(2, "https://plums.example", title="Plums")
    assert call(conn, READ, id="bm02")[1]["done"] == "Karakeep holds no text of Plums yet"


@pytest.mark.parametrize(
    ("value", "why"), [("never", "is turned off"), ("approved_only", "asks first")]
)
def test_saves_nothing_unless_the_gate_allows_but_reads_still_work(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep, value: autonomy.Tier, why: str
) -> None:
    tier(value)
    assert call(conn, url=URL)[1] == {
        "done": f"Didn't save the link in Karakeep: Karakeep write {why} in Autonomy",
        "saved": False,
    }
    assert karakeep.calls == []
    karakeep.held["bm01"] = bookmark(1, URL, title="Keeping pears")
    assert call(conn, SEARCH, query="pears")[1]["bookmarks"][0]["id"] == "bm01"
    assert call(conn, READ, id="bm01")[1]["found"] is True


def test_failures_are_plain_tool_errors_that_never_show_the_key(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    karakeep.refuse = 401
    for tool, args in ((SAVE, {"url": URL}), (SEARCH, {"query": "x"}), (READ, {"id": "bm01"})):
        error, text = call(conn, tool, **args)
        assert error and "Karakeep refused the API key" in text and KEY not in text
    row = conn.execute("SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)).fetchone()
    assert row[0] and KEY not in row[0]
    karakeep.refuse, karakeep.down = None, True
    error, text = call(conn, RECENT)
    assert error and "Karakeep could not be reached at the address in the settings" in text


def test_the_key_is_a_secret_setting_and_the_address_may_end_in_the_api_path(
    conn: sqlite3.Connection, tier: Setter, karakeep: Karakeep
) -> None:
    manifest = json.loads((PLUGINS / ID / "plugin.json").read_text())
    props = manifest["config_schema"]["properties"]
    assert props["api_key"]["writeOnly"] is True and "writeOnly" not in props["base_url"]
    assert manifest["config_schema"]["required"] == ["base_url", "api_key"]
    tools = {t["name"]: t for t in manifest["triggers"] if t["type"] == "tool"}
    assert all(tools[name]["read_only"] for name in ("search", "recent", "read"))
    assert "read_only" not in tools["save_link"]
    registry.enable(conn, ID, {"base_url": BASE + "/api/v1/", "api_key": KEY})
    call(conn, RECENT)
    assert karakeep.calls[-1].full_url.startswith(f"{BASE}/api/v1/bookmarks?")


async def test_a_capture_that_is_a_link_ends_with_a_saved_in_karakeep_line(
    client: httpx.AsyncClient,
    tier: Setter,
    karakeep: Karakeep,
    db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = FakeHarness(db_path)

    def port(scope: Scope) -> FakeHarness:
        harness.scopes.append(scope)
        return harness

    monkeypatch.setattr(capture, "harness_port", port)

    def rows(sql: str, *args: Any) -> list[sqlite3.Row]:
        return _rows(db_path, sql, *args)

    harness.plan = [(SAVE, {"url": URL, "note": "for winter"})]
    note = await ingest(client, f"{URL} for winter")

    assert SAVE in harness.calls[0]["allowed_tools"]
    (row,) = lines_of(rows, note["id"])
    assert texts(row) == [("Saved in Karakeep", True)]
    assert karakeep.sent() == [{"type": "link", "url": URL, "source": "api", "note": "for winter"}]
    # a search alone is no action on the note: it leaves no line
    harness.plan = [(SEARCH, {"query": "pears"})]
    other = await ingest(client, "what did I keep about pears?")
    assert lines_of(rows, other["id"]) == []


def _rows(db_path: Path, sql: str, *args: Any) -> list[sqlite3.Row]:
    conn = db.connect(db_path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()
