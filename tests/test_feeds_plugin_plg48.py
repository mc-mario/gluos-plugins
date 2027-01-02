"""PLG.48: the feeds plugin, Hacker News and RSS or Atom feeds in cards of tabs.

The repo's real ``plugins/`` folder, database and runtime; the only fake is the outbound HTTP call
(``urllib.request.urlopen``), so no test touches the network and none can reach a model.
"""

import email.message
import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from glueos import agentic, validation
from glueos.plugins import health as health_mod
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from glueos.schemas import RunRow

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "feeds"
HN = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=15"
BLOG = "https://example.com/blog/feed.xml"
ATOM = "https://news.example.org/atom"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "*/30 * * * *"}
RFC822 = "%a, %d %b %Y %H:%M:%S +0000"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
EPOCH = int(NOW.timestamp())


def hit(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "objectID": str(1000 + n),
        "title": f"Story {n}",
        "url": f"https://www.site{n}.example/post",
        "points": 100 + n,
        "num_comments": n,
        "created_at_i": EPOCH - 3600 * (n + 1),
        **extra,
    }


def front_page(count: int = 3) -> bytes:
    return json.dumps({"hits": [hit(n) for n in range(count)]}).encode()


def rss(count: int = 3) -> bytes:
    items = "".join(
        f"<item><title>Post {n}</title><link>/blog/post-{n}</link>"
        f"<comments>https://example.com/c/{n}</comments>"
        f"<pubDate>{(NOW - timedelta(days=n + 1)).strftime(RFC822)}</pubDate>"
        "</item>"
        for n in range(count)
    )
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>The Blog</title>{items}'
        "</channel></rss>"
    ).encode()


def atom(count: int = 2) -> bytes:
    entries = "".join(
        f"<entry><title>Entry {n}</title>"
        f'<link rel="self" href="https://news.example.org/self/{n}"/>'
        f'<link rel="alternate" href="https://news.example.org/e/{n}"/>'
        f"<updated>{(NOW - timedelta(hours=n + 2)).strftime('%Y-%m-%dT%H:%M:%SZ')}</updated>"
        "</entry>"
        for n in range(count)
    )
    return (
        f'<feed xmlns="http://www.w3.org/2005/Atom"><title>News</title>{entries}</feed>'
    ).encode()


class FakeResponse(io.BytesIO):
    def read(self, size: int | None = -1) -> bytes:
        return super().read(size)


class Network:
    """Stands in for ``urllib.request.urlopen``: the answer (bytes or an exception) per address."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {HN: front_page(), BLOG: rss(), ATOM: atom()}
        self.requests: list[tuple[str, float | None]] = []

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append((request.full_url, timeout))
        answer = self.answers[request.full_url]
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse(answer)

    def reads(self, address: str) -> int:
        return [url for url, _ in self.requests].count(address)


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> Network:
    fake = Network()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def installed(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the feeds plugin must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    for found in registry.discover(PLUGINS):
        registry.install(conn, found)
    return conn


def of(*texts: str) -> list[Any]:
    """The ``sources`` setting with these, unnamed."""
    return [{"source": text} for text in texts]


TABS: dict[str, Any] = {
    "card1_name": "Morning",
    "sources": [{"source": "hn"}, {"name": "The blog", "source": BLOG}],
}


def run(
    conn: sqlite3.Connection,
    trigger: dict[str, JsonValue] = CRON,
    payload: dict[str, JsonValue] | None = None,
    at: datetime = NOW,
) -> JsonValue:
    result, published = runtime.run_plugin(
        conn, ID, trigger, payload or {}, plugins_dir=PLUGINS, policy=Policy(), at=at
    )
    runtime.announce(published)
    return result


def card(conn: sqlite3.Connection, n: int = 1) -> dict[str, dict[str, Any]]:
    row = conn.execute(
        "SELECT json(a2ui_components) AS c, expires_at FROM surfaces WHERE surface_id = ?",
        (f"plugin:feeds:card-{n}",),
    ).fetchone()
    assert row is not None
    return {c["id"]: c for c in json.loads(row["c"])}


def published(conn: sqlite3.Connection) -> bool:
    found = conn.execute("SELECT 1 FROM surfaces WHERE producer = 'plugin:feeds'")
    return found.fetchone() is not None


def rows_of(components: dict[str, dict[str, Any]], tab: int) -> list[dict[str, Any]]:
    (child,) = [c for c in components.values() if c["component"] == "Tabs"][0]["tabs"][tab:][:1]
    listed = [components[i] for i in components[child["child"]]["children"]]
    keep = ("action", "doneLabel")  # every row's Keep: tests/test_feeds_keep_plg50.py
    return [
        {k: v for k, v in r.items() if k not in keep}
        for c in listed
        if c["component"] == "List"
        for r in c["items"]
    ]


def records(conn: sqlite3.Connection) -> dict[str, Any]:
    found = conn.execute(
        "SELECT id, json(data) AS data FROM plugin_records WHERE plugin_id = ? ORDER BY id", (ID,)
    )
    return {r["id"]: json.loads(r["data"]) for r in found}


def runs(conn: sqlite3.Connection) -> list[RunRow]:
    return [RunRow.model_validate(dict(r)) for r in conn.execute("SELECT * FROM runs")]


# --- shipped as a bundled plugin, off until turned on ---


def test_the_repo_ships_feeds_off_with_a_handler_and_no_prompt() -> None:
    folder = PLUGINS / ID
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith(("_", "."))) == [
        "handler.py",
        "plugin.json",
    ]
    doc = json.loads((folder / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert doc["mode"] == "deterministic" and "prompt" not in doc["entry"]
    assert doc["capabilities"] == [
        "objects:create",  # Keep as a note (PLG.50)
        "records:read",
        "records:write",
        "surfaces:glance",
        "tools:karakeep.save_link",  # Keep in Karakeep (PLG.50)
    ]
    assert {"type": "cron", "expr": "*/30 * * * *"} in doc["triggers"]
    assert {"type": "action", "id": "refresh"} in doc["triggers"]
    assert [b["surface_id"] for b in doc["home_blocks"]] == ["plugin:feeds:card-1"]  # WEB.167
    assert "one card" in doc["description"] and "three" not in doc["description"]


def test_it_is_installed_off_and_a_cron_tick_does_nothing_until_it_is_turned_on(
    installed: sqlite3.Connection, network: Network
) -> None:
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None and plugin.enabled is False
    with pytest.raises(runtime.PluginUnavailable):
        run(installed)
    assert network.requests == []


# --- both kinds of source, as tabs ---


def test_a_card_gets_a_tab_per_source_with_rows_of_figures(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    assert run(installed) == {"cards": 1, "sources": 2, "failed": 0}
    assert sorted(network.requests) == sorted([(HN, 10), (BLOG, 10)])  # one read each, a timeout
    shown = card(installed)
    assert validation.validate_surface({"slot": "glance", "components": list(shown.values())}) == []
    tabs = shown["root"]["tabs"]
    assert tabs == [
        {"label": "Hacker News", "child": "tab0", "color": "2", "letter": "H"},
        {"label": "The blog", "child": "tab1", "color": "3", "letter": "T"},
    ]
    hn, blog = rows_of(shown, 0), rows_of(shown, 1)
    assert hn[0] == {
        "title": "Story 0",
        "address": "https://news.ycombinator.com/item?id=1000",
        "figures": ["1 h", "100 points", "0 comments", "site0.example"],
    }
    assert hn[1]["figures"] == ["2 h", "101 points", "1 comment", "site1.example"]
    assert blog[0] == {
        "title": "Post 0",
        "address": "https://example.com/blog/post-0",  # relative links resolve against the feed
        "figures": ["1 d", "example.com"],
    }
    assert [r["title"] for r in blog] == ["Post 0", "Post 1", "Post 2"]
    for row in hn + blog:
        assert all(len(f) <= 32 for f in row["figures"])  # the quiet line: plain strings


def test_an_atom_feed_reads_the_alternate_link_and_names_the_tab_after_the_feed(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": of(ATOM, "hn")})
    run(installed)
    shown = card(installed)
    assert [t["label"] for t in shown["root"]["tabs"]] == ["News", "Hacker News"]
    assert rows_of(shown, 0) == [
        {"title": "Entry 0", "address": "https://news.example.org/e/0",
         "figures": ["2 h", "news.example.org"]},
        {"title": "Entry 1", "address": "https://news.example.org/e/1",
         "figures": ["3 h", "news.example.org"]},
    ]  # fmt: skip


def test_one_source_is_a_plain_list_with_its_name_and_an_empty_card_leaves_home(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": of(BLOG)})
    run(installed)
    assert card(installed)["root"]["component"] == "Column"
    network.answers[BLOG] = b"<rss><channel><title>Quiet</title></channel></rss>"
    run(installed)
    assert not published(installed)
    network.answers[BLOG] = rss(2)
    run(installed)
    assert card(installed)["list0"]["title"] == "The Blog"


def test_an_empty_feed_beside_one_with_rows_says_so_on_its_tab(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    network.answers[BLOG] = b"<rss><channel><title>Quiet</title></channel></rss>"
    run(installed)
    shown = card(installed)
    assert shown["list1"]["text"] == "Nothing in this feed right now" and rows_of(shown, 0)


def test_a_source_written_twice_is_one_tab_read_once(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": of("hn", "hn", ATOM)})
    assert run(installed) == {"cards": 1, "sources": 2, "failed": 0}
    assert network.reads(HN) == 1
    assert sorted(records(installed)) == ["card1-source1", "card1-source3"]
    assert [t["label"] for t in card(installed)["root"]["tabs"]] == ["Hacker News", "News"]


# --- the caps ---


def test_a_source_keeps_the_newest_15_items_and_the_card_shows_six_before_show_more(
    installed: sqlite3.Connection, network: Network
) -> None:
    network.answers[HN] = front_page(30)
    network.answers[BLOG] = rss(30)
    registry.enable(installed, ID, TABS)
    run(installed)
    kept = records(installed)
    assert [len(kept[k]["items"]) for k in kept] == [15, 15]
    # the feed's own order was newest first; a shuffled feed is sorted newest first
    assert [i["title"] for i in kept["card1-source2"]["items"]][:2] == ["Post 0", "Post 1"]
    shown = card(installed)
    assert shown["list0"]["showFirst"] == 6 and len(shown["list0"]["items"]) == 15


def test_one_card_of_twenty_sources_and_no_more(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources: list[Any] = [
        {"name": f"S{m}", "source": f"https://feeds.example/{m}"} for m in range(1, 21)
    ]
    for source in sources:
        network.answers[source["source"]] = rss(1)
    registry.enable(installed, ID, {"card1_name": "News", "sources": sources})
    assert run(installed) == {"cards": 1, "sources": 20, "failed": 0}
    tabs = card(installed)["root"]["tabs"]
    assert [t["label"] for t in tabs] == [f"S{m}" for m in range(1, 21)]
    with pytest.raises(Exception):  # noqa: B017 - a 21st source is not in the settings
        registry.enable(installed, ID, {"sources": [*sources, {"source": "hn"}]})


def test_cards_two_and_three_become_tabs_of_the_one_card_on_upgrade(
    installed: sqlite3.Connection, network: Network
) -> None:
    """An install that had three cards: their sources are the tabs after card 1's, in order,
    a source seen before dropped; card 1's tags apply; cards 2 and 3 end once and for all."""
    installed.execute(
        "INSERT INTO plugin_records (plugin_id, collection, id, space_id, data)"
        " SELECT 'feeds', 'source', 'card2-source1', id, jsonb(?) FROM spaces",
        (json.dumps({"kind": "feed", "address": "https://c.example/feed", "name": "Second",
                     "read_at": None, "error": None, "items": []}),),
    )  # fmt: skip
    for n in (2, 3):  # what the three-card version had published
        installed.execute(
            "INSERT INTO surfaces"
            " (surface_id, slot, producer, a2ui_components, position, expires_at)"
            " VALUES (?, 'glance', 'plugin:feeds', jsonb(?), 0, '2026-12-11T15:00:00.000Z')",
            (f"plugin:feeds:card-{n}", json.dumps([{"id": "root", "component": "Column"}])),
        )
    network.answers["https://b.example/feed"] = rss(1)
    network.answers["https://c.example/feed"] = rss(1)
    old: dict[str, Any] = {
        "card1_source1": "hn",
        "card1_source3": "Blog https://b.example/feed",  # a gap before it: skipped
        "card1_tags": "read",
        "card2_source1": "Second https://c.example/feed",
        "card2_source2": "hn",  # seen in card 1: dropped
        "card3_source1": f"Third {ATOM}",
        "card3_source2": "Blog https://b.example/feed",  # seen in card 1: dropped
    }
    plugin = registry.get_plugin(installed, ID)
    assert plugin is not None
    registry.enable(installed, ID, registry.moved_settings(plugin.manifest, old))
    assert run(installed) == {"cards": 1, "sources": 4, "failed": 0}
    shown = card(installed)
    assert [t["label"] for t in shown["root"]["tabs"]] == ["Hacker News", "Blog", "Second", "Third"]
    assert network.reads(HN) == 1
    ends = {
        r["surface_id"]: r["expires_at"]
        for r in installed.execute(
            "SELECT surface_id, expires_at FROM surfaces WHERE producer = 'plugin:feeds'"
        )
    }
    assert ends["plugin:feeds:card-2"] < "2026-12-11T12:00:00"  # ended, not lingering three hours
    assert ends["plugin:feeds:card-3"] < "2026-12-11T12:00:00"
    assert ends["plugin:feeds:card-1"].startswith("2026-12-11T15:00:00")
    marker = records(installed)["one-card"]
    assert run(installed, at=NOW + timedelta(minutes=30)) == {"cards": 1, "sources": 4, "failed": 0}
    assert records(installed)["one-card"] == marker  # once: a second run changes nothing of it
    assert sorted(records(installed)) == [
        "card1-source1", "card1-source2", "card1-source3", "card1-source5", "one-card",
    ]  # fmt: skip


def test_a_fresh_install_has_nothing_to_retire(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    run(installed)
    assert "one-card" not in records(installed)
    assert (
        installed.execute(
            "SELECT surface_id FROM surfaces WHERE producer = 'plugin:feeds'"
        ).fetchall()[0][0]
        == "plugin:feeds:card-1"
    )


def test_the_size_cap_and_the_timeout_make_a_source_fail_not_the_run(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    network.answers[HN] = b"x" * 1_000_001  # one byte over the cap
    network.answers[BLOG] = TimeoutError("timed out")
    with pytest.raises(Exception, match="No source could be read"):
        run(installed)
    saved = records(installed)
    assert saved["card1-source1"]["error"] == "Its answer is too large"
    assert saved["card1-source2"]["error"] == "Took too long to answer"
    network.answers[BLOG] = urllib.error.URLError(TimeoutError("timed out"))
    network.answers[HN] = front_page()
    run(installed)
    assert records(installed)["card1-source2"]["error"] == "Took too long to answer"


# --- failures ---


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(BLOG, code, "Error", email.message.Message(), io.BytesIO(b""))


def test_a_failing_source_keeps_its_last_items_says_so_on_its_tab_and_spares_the_others(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    run(installed)
    network.answers[BLOG] = http_error(503)
    later = NOW + timedelta(hours=2)
    assert run(installed, at=later) == {"cards": 1, "sources": 2, "failed": 1}
    shown = card(installed)
    assert [r["title"] for r in rows_of(shown, 1)] == ["Post 0", "Post 1", "Post 2"]  # kept
    badge = shown["badge1"]
    assert (badge["component"], badge["status"], badge["source"]) == (
        "SourceHealthBadge", "degraded", "The blog",
    )  # fmt: skip
    assert badge["detail"] == "Answered HTTP 503. Showing what was read 2 h ago."
    assert badge["lastOkAt"] == "2026-12-11T12:00:00Z"
    assert "badge0" not in shown  # the healthy tab carries no badge
    network.answers[HN] = front_page(1)  # the other source still moves on
    run(installed, at=later)
    assert [r["title"] for r in rows_of(card(installed), 0)] == ["Story 0"]
    assert [r.status for r in runs(installed)] == ["ok", "ok", "ok"]
    assert health_mod.plugin_health(installed, ID).state == "ok"
    network.answers[BLOG] = rss(1)  # back: the badge goes
    run(installed, at=later)
    assert "badge1" not in card(installed)


def test_a_source_that_never_worked_is_failing_with_nothing_to_show(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": [*TABS["sources"], *of("not an address")]})
    network.answers[BLOG] = b"<html><body>not a feed</body></html>"
    run(installed)
    shown = card(installed)
    assert shown["badge1"]["status"] == "failing"
    assert shown["badge1"]["detail"] == (
        "Is not an RSS or Atom feed it can read. Nothing has been read from it yet."
    )
    assert shown["badge2"]["detail"].startswith("Write hn, or a web address")
    assert shown["tab1"]["children"] == ["badge1"]  # no rows, only the reason


def test_every_source_failing_with_nothing_read_leaves_no_card_and_the_run_says_why(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    network.answers[HN] = http_error(500)
    network.answers[BLOG] = urllib.error.URLError("no route")
    with pytest.raises(Exception, match="No source could be read"):
        run(installed)
    assert not published(installed)
    (recorded,) = runs(installed)
    assert recorded.status == "error"
    state = health_mod.plugin_health(installed, ID)
    assert state.state == "failed"
    assert state.message is not None and "No source could be read" in state.message
    assert "Could not be reached" in state.message
    assert "example.com" not in state.message  # no address in the owner's words
    network.answers[BLOG] = rss(1)
    run(installed, at=NOW + timedelta(minutes=30))
    assert rows_of(card(installed), 1)  # back with its first row


def test_a_feed_with_an_entity_declaration_is_refused_unread(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    network.answers[BLOG] = (
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel>'
        b"<item><title>&a;&a;</title><link>https://example.com/x</link></item></channel></rss>"
    )
    run(installed)
    assert card(installed)["badge1"]["detail"].startswith("Is not an RSS or Atom feed")


def test_rows_never_link_anywhere_but_the_web(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": of(BLOG, "hn")})
    network.answers[BLOG] = (
        b"<rss><channel><title>B</title>"
        b"<item><title>Script</title><link>javascript:alert(1)</link></item>"
        b"<item><title>Fine</title><link>https://example.com/fine</link></item>"
        b"</channel></rss>"
    )
    run(installed)
    assert [r["address"] for r in rows_of(card(installed), 0)] == ["https://example.com/fine"]


# --- refresh, settings changes and the surface's life ---


def test_refresh_reads_every_tab_and_a_removed_source_leaves_no_record(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, TABS)
    run(installed, {"type": "action", "id": "refresh"})
    assert sorted(records(installed)) == ["card1-source1", "card1-source2"]
    registry.enable(installed, ID, {"sources": of("hn")})
    run(installed)
    assert sorted(records(installed)) == ["card1-source1"]


def test_a_surface_lives_three_hours_and_nothing_is_published_without_a_source(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"card1_name": "Empty"})
    assert run(installed) is None and network.requests == []
    assert (
        installed.execute(
            "SELECT count(*) FROM surfaces WHERE producer = 'plugin:feeds'"
        ).fetchone()[0]
        == 0
    )
    registry.enable(installed, ID, TABS)
    run(installed)
    expires = installed.execute(
        "SELECT expires_at FROM surfaces WHERE producer = 'plugin:feeds'"
    ).fetchone()[0]
    assert expires.startswith("2026-12-11T15:00:00")
    registry.enable(installed, ID, {"card1_name": "Empty"})
    run(installed)
    assert not published(installed)  # every source taken out: the card goes now, not in 3 hours


def test_another_source_in_a_place_does_not_borrow_the_old_items(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": of(BLOG, "hn")})
    run(installed)
    registry.enable(installed, ID, {"sources": of(ATOM, "hn")})
    network.answers[ATOM] = http_error(404)
    run(installed)
    assert card(installed)["badge0"]["status"] == "failing"  # not "degraded" with the blog's rows


def test_a_source_that_moves_takes_its_items_and_its_keep_with_it(
    installed: sqlite3.Connection, network: Network
) -> None:
    registry.enable(installed, ID, {"sources": of(BLOG, "hn"), "card1_keep": "Notes"})
    run(installed)

    def keep_of(tab: int) -> Any:
        return card(installed)[f"list{tab}"]["items"][0]["action"]["action"]["event"]["context"]

    press = keep_of(1)
    registry.enable(installed, ID, {"sources": of(ATOM, "hn", BLOG), "card1_keep": "Notes"})
    keep: dict[str, JsonValue] = {"type": "action", "id": "keep"}
    assert run(installed, keep, press) == {"done": "Kept"}  # before the card is read again
    shown = card(installed)
    assert shown["list1"]["items"][0]["done"] is True
    assert [r["title"] for r in rows_of(shown, 2)] == ["Post 0", "Post 1", "Post 2"]
    assert run(installed, keep, keep_of(2)) == {"done": "Kept"}
    network.answers[BLOG] = http_error(503)
    run(installed)
    assert [r["title"] for r in rows_of(card(installed), 2)] == ["Post 0", "Post 1", "Post 2"]
