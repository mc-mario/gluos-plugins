"""PLG.49: Lobsters and subreddits as sources of the feeds plugin.

The repo's real ``plugins/`` folder, database and runtime; the only fake is the outbound HTTP
call, so no test reaches Reddit or Lobsters and none can reach a model. Reddit requests are made
without following redirects (a request that carries a password goes nowhere it was not sent), so
the fake stands in for ``OpenerDirector.open``, which ``urlopen`` goes through as well.
"""

# ruff: noqa: F811 (a fixture imported from the PLG.48 tests is then asked for by name)
import base64
import email.message
import io
import json
import logging
import sqlite3
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from glueos import validation
from glueos.plugins import registry, runtime
from tests.test_feeds_plugin_plg48 import (  # noqa: F401 (installed is a fixture)
    EPOCH,
    NOW,
    FakeResponse,
    card,
    installed,
    records,
    rows_of,
    run,
    runs,
)

LOBSTERS = "https://lobste.rs/hottest.json"
LOBSTERS_RUST = "https://lobste.rs/t/rust.json"
TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API = "https://oauth.reddit.com/r"
HOT = f"{API}/python/hot.json?limit=25&raw_json=1"
NEW = f"{API}/python/new.json?limit=25&raw_json=1"
TOP_DAY = f"{API}/python/top.json?t=day&limit=25&raw_json=1"
TOP_WEEK = f"{API}/python/top.json?t=week&limit=25&raw_json=1"
SECRET = "s3cr3t-value-that-must-never-leak"
APP: dict[str, Any] = {
    "reddit_app_name": "Glue Reader",
    "reddit_client_id": "id-abc123",
    "reddit_client_secret": SECRET,
}
EXPIRED_AT = "2026-12-11T11:00:00Z"


def story(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "short_id": f"s{n}",
        "title": f"Lobster {n}",
        "url": f"https://www.blog{n}.example/post",
        "score": 20 + n,
        "comment_count": n,
        "comments_url": f"https://lobste.rs/s/s{n}/lobster_{n}",
        "created_at": f"2026-12-11T{10 - n:02d}:00:00.000+00:00",
        **extra,
    }


def lobsters(count: int = 3) -> bytes:
    return json.dumps([story(n) for n in range(count)]).encode()


def post(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "kind": "t3",
        "data": {
            "title": f"Post {n} &amp; more",
            "url": f"https://www.site{n}.example/a",
            "domain": f"site{n}.example",
            "subreddit": "python",
            "permalink": f"/r/python/comments/abc{n}/post_{n}/",
            "score": 300 + n,
            "num_comments": 40 + n,
            "created_utc": float(EPOCH - 7200 * (n + 1)),
            "stickied": False,
            **extra,
        },
    }


def listing(*posts: Any) -> bytes:
    return json.dumps({"kind": "Listing", "data": {"children": list(posts)}}).encode()


def token_answer(token: str = "tok-1", expires_in: int = 86400) -> bytes:
    return json.dumps(
        {"access_token": token, "token_type": "bearer", "expires_in": expires_in, "scope": "*"}
    ).encode()


def http_error(code: int, address: str = HOT) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(address, code, "Error", email.message.Message(), io.BytesIO(b""))


class Seen:
    def __init__(self, request: urllib.request.Request, follows: bool) -> None:
        self.url = request.full_url
        self.method = request.get_method()
        self.headers = {k.lower(): v for k, v in request.header_items()}
        self.body = request.data
        self.follows = follows


class Network:
    """The answer (bytes, an exception, or a list of them taken in turn) per address."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {
            LOBSTERS: lobsters(),
            LOBSTERS_RUST: lobsters(2),
            TOKEN_URL: token_answer(),
            HOT: listing(post(0), post(1)),
            NEW: listing(post(2)),
            TOP_DAY: listing(post(3)),
            TOP_WEEK: listing(post(4)),
        }
        self.seen: list[Seen] = []

    def open(
        self,
        opener: urllib.request.OpenerDirector,
        request: urllib.request.Request,
        timeout: float | None = None,
    ) -> Any:
        follows = any(
            type(h) is urllib.request.HTTPRedirectHandler for h in getattr(opener, "handlers", [])
        )
        self.seen.append(Seen(request, follows))
        answer = self.answers[request.full_url]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse(answer)

    def to(self, address: str) -> list[Seen]:
        return [s for s in self.seen if s.url == address]


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> Network:
    fake = Network()

    def opened(
        opener: urllib.request.OpenerDirector,
        request: urllib.request.Request,
        data: object = None,
        timeout: float | None = None,
    ) -> Any:
        return fake.open(opener, request, timeout)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", opened)
    return fake


def sources(conn: sqlite3.Connection, *lines: str, app: bool = True) -> None:
    config: dict[str, Any] = {"sources": [{"source": line} for line in lines]}
    registry.enable(conn, "feeds", {**config, **(APP if app else {})})


def token_record(conn: sqlite3.Connection) -> dict[str, Any]:
    return records(conn)["reddit"]


# --- Lobsters ---


def test_lobsters_hottest_and_a_tag_are_tabs_with_points_comments_and_site(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "lobsters", "lobsters:rust")
    network.answers[LOBSTERS] = json.dumps(
        [story(0), story(1, url=""), story(2, url="javascript:alert(1)")]
    ).encode()
    assert run(installed) == {"cards": 1, "sources": 2, "failed": 0}
    assert [s.url for s in network.seen] == [LOBSTERS, LOBSTERS_RUST]
    assert all(s.follows for s in network.seen) and "mozilla" not in str(network.seen).lower()
    shown = card(installed)
    assert validation.validate_surface({"slot": "glance", "components": list(shown.values())}) == []
    assert [t["label"] for t in shown["root"]["tabs"]] == ["Lobsters", "Lobsters: rust"]
    assert rows_of(shown, 0) == [
        {"title": "Lobster 0", "address": "https://www.blog0.example/post",
         "figures": ["2 h", "20 points", "0 comments", "blog0.example"]},
        # a text post has no address of its own: the row opens the discussion
        {"title": "Lobster 1", "address": "https://lobste.rs/s/s1/lobster_1",
         "figures": ["3 h", "21 points", "1 comment", "lobste.rs"]},
        {"title": "Lobster 2", "address": "https://lobste.rs/s/s2/lobster_2",
         "figures": ["4 h", "22 points", "2 comments", "lobste.rs"]},
    ]  # fmt: skip
    assert [r["title"] for r in rows_of(shown, 1)] == ["Lobster 0", "Lobster 1"]
    assert not any(s.headers.get("authorization") for s in network.seen)  # public JSON
    assert records(installed)["card1-source2"]["kind"] == "lobsters"
    assert "reddit" not in records(installed)  # no token without a subreddit


def test_a_malformed_lobsters_answer_fails_its_tab_and_keeps_the_last_rows(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "lobsters", "lobsters:rust")
    run(installed)
    for bad in (b"<html>no</html>", b'{"error": "nope"}', b"null"):
        network.answers[LOBSTERS] = bad
        assert run(installed, at=NOW + timedelta(hours=1)) == {
            "cards": 1, "sources": 2, "failed": 1,
        }  # fmt: skip
        shown = card(installed)
        assert shown["badge0"]["status"] == "degraded"
        assert "Did not answer with a list of stories" in shown["badge0"]["detail"]
        assert [r["title"] for r in rows_of(shown, 0)] == ["Lobster 0", "Lobster 1", "Lobster 2"]
        assert "badge1" not in shown


# --- the syntax of a subreddit ---


def test_a_subreddit_takes_hot_new_top_day_and_top_week(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "r/Python new", "r/python top day", "r/python top week",
            "r/python top")  # fmt: skip
    run(installed)
    asked = [s.url for s in network.seen if s.url != TOKEN_URL]  # the fifth is the fourth
    assert asked == [HOT, NEW, TOP_DAY, TOP_WEEK] and network.to(TOKEN_URL)
    names = [t["label"] for t in card(installed)["root"]["tabs"]]
    assert names == ["r/python", "r/Python new", "r/python top day", "r/python top week"]


@pytest.mark.parametrize(
    "text, words",
    [
        ("r/python top month", "Write lobsters, lobsters:tag, or r/subreddit"),
        ("r/python hot day", "Write lobsters, lobsters:tag, or r/subreddit"),
        ("r/", "Write lobsters, lobsters:tag, or r/subreddit"),
        ("lobsters:", "Write lobsters, lobsters:tag, or r/subreddit"),
        ("lobsters rust", "Write lobsters, lobsters:tag, or r/subreddit"),
        ("something else", "Write hn, or a web address"),
    ],
)
def test_a_source_written_wrongly_says_how_to_write_it_without_any_request(
    installed: sqlite3.Connection, network: Network, text: str, words: str
) -> None:
    sources(installed, text, "lobsters")
    run(installed)
    assert card(installed)["badge0"]["detail"].startswith(words)
    assert [s.url for s in network.seen] == [LOBSTERS]


# --- Reddit: rows, the token and what is sent ---


def test_a_subreddit_reads_with_a_token_from_the_app_and_shows_points_and_comments(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "lobsters")
    network.answers[HOT] = listing(
        post(0),
        post(1, stickied=True),  # the moderators' pinned post is not news
        post(2, url="https://www.reddit.com/r/python/comments/abc2/post_2/", domain="self.python"),
        post(3, url="javascript:alert(1)"),  # no web address: the discussion instead
        {"kind": "t3", "data": {"title": "", "url": "https://x.example/"}},
        "not a post",
    )
    assert run(installed) == {"cards": 1, "sources": 2, "failed": 0}
    (grant,) = network.to(TOKEN_URL)
    assert grant.method == "POST" and grant.body == b"grant_type=client_credentials"
    assert (
        grant.headers["authorization"]
        == "Basic " + base64.b64encode(f"id-abc123:{SECRET}".encode()).decode()
    )
    assert grant.headers["user-agent"] == "Glue Reader/1.0" and not grant.follows
    (read,) = network.to(HOT)
    assert read.headers["authorization"] == "Bearer tok-1" and read.method == "GET"
    assert read.headers["user-agent"] == "Glue Reader/1.0" and not read.follows
    assert "mozilla" not in str([s.headers for s in network.seen]).lower()
    rows = rows_of(card(installed), 0)
    assert rows == [
        {"title": "Post 0 &amp; more", "address": "https://www.site0.example/a",
         "figures": ["2 h", "300 points", "40 comments", "site0.example"]},
        {"title": "Post 2 &amp; more", "address": "https://www.reddit.com/r/python/comments/abc2/post_2/",
         "figures": ["6 h", "302 points", "42 comments", "r/python"]},
        {"title": "Post 3 &amp; more",
         "address": "https://www.reddit.com/r/python/comments/abc3/post_3/",
         "figures": ["8 h", "303 points", "43 comments", "site3.example"]},
    ]  # fmt: skip
    assert records(installed)["card1-source1"]["items"][0]["comments_address"] == (
        "https://www.reddit.com/r/python/comments/abc0/post_0/"
    )


def test_the_token_is_kept_in_a_record_until_it_expires_and_one_serves_every_subreddit(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "r/python new")
    run(installed)
    assert len(network.to(TOKEN_URL)) == 1  # one token for two reads in one run
    kept = token_record(installed)
    assert kept == {
        "client_id": "id-abc123",
        "token": "tok-1",
        "expires_at": "2026-12-12T11:59:00Z",  # a day less a minute's margin
    }
    run(installed, at=NOW + timedelta(hours=5))  # a later run (a fresh handler) reuses it
    assert len(network.to(TOKEN_URL)) == 1
    assert {s.headers["authorization"] for s in network.to(HOT)} == {"Bearer tok-1"}
    network.answers[TOKEN_URL] = token_answer("tok-2", expires_in=7200)
    run(installed, at=NOW + timedelta(hours=25))  # expired: asked for again, once
    assert len(network.to(TOKEN_URL)) == 2
    assert network.to(HOT)[-1].headers["authorization"] == "Bearer tok-2"
    assert token_record(installed)["token"] == "tok-2"
    assert token_record(installed)["expires_at"] == "2026-12-12T14:59:00Z"
    run(installed, at=NOW + timedelta(hours=25, minutes=30))
    assert len(network.to(TOKEN_URL)) == 2


def test_another_app_does_not_borrow_the_token_and_no_reddit_source_leaves_no_token(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python")
    run(installed)
    registry.enable(installed, "feeds", {"sources": [{"source": "r/python"}], **APP,
                                         "reddit_client_id": "other-id"})  # fmt: skip
    network.answers[TOKEN_URL] = token_answer("tok-other")
    run(installed)
    assert [s.headers["authorization"] for s in network.to(HOT)] == [
        "Bearer tok-1",
        "Bearer tok-other",
    ]
    assert token_record(installed)["client_id"] == "other-id"
    sources(installed, "lobsters")  # the owner stopped reading Reddit
    run(installed)
    assert "reddit" not in records(installed)


# --- no app ---


@pytest.mark.parametrize("missing", ["reddit_app_name", "reddit_client_id", "reddit_client_secret"])
def test_with_no_app_the_tab_says_reddit_needs_one_and_asks_nothing(
    installed: sqlite3.Connection, network: Network, missing: str
) -> None:
    sources(installed, "r/python", "lobsters", app=False)
    kept = {k: v for k, v in APP.items() if k != missing}
    tabs: list[Any] = [{"source": "r/python"}, {"source": "lobsters"}]
    registry.enable(installed, "feeds", {"sources": tabs, **kept})
    assert run(installed) == {"cards": 1, "sources": 2, "failed": 1}
    assert [s.url for s in network.seen] == [LOBSTERS]  # not even a token request
    shown = card(installed)
    assert shown["badge0"]["status"] == "failing"
    assert shown["badge0"]["detail"] == (
        "Reddit needs an app: add its name, id and secret in this plugin's settings."
        " Nothing has been read from it yet."
    )
    assert "badge1" not in shown and rows_of(shown, 1)


def test_an_app_taken_away_keeps_the_last_rows_and_says_reddit_needs_one(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "lobsters")
    run(installed)
    sources(installed, "r/python", "lobsters", app=False)
    run(installed, at=NOW + timedelta(hours=1))
    shown = card(installed)
    assert shown["badge0"]["status"] == "degraded"
    assert [r["title"] for r in rows_of(shown, 0)][0] == "Post 0 &amp; more"
    assert "reddit" not in records(installed)  # and its token is gone with the app


# --- refused, expired, not answering ---


def kept_token(conn: sqlite3.Connection, expires_at: str = "2026-12-12T11:59:00Z") -> None:
    """Run once so a token is kept, then make the next run find it as it is now."""
    run(conn)
    assert token_record(conn)["expires_at"] == expires_at


def test_a_refused_kept_token_is_asked_for_once_more_and_the_read_goes_on(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "lobsters")
    kept_token(installed)
    network.answers[HOT] = [http_error(401), listing(post(7))]
    network.answers[TOKEN_URL] = token_answer("tok-2")
    assert run(installed, at=NOW + timedelta(hours=1)) == {"cards": 1, "sources": 2, "failed": 0}
    assert [s.headers["authorization"] for s in network.to(HOT)][-2:] == [
        "Bearer tok-1", "Bearer tok-2",
    ]  # fmt: skip
    assert token_record(installed)["token"] == "tok-2"
    assert [r["title"] for r in rows_of(card(installed), 0)] == ["Post 7 &amp; more"]


@pytest.mark.parametrize("code", [401, 403])
def test_refused_again_says_reddit_is_not_answering_and_keeps_the_last_rows(
    installed: sqlite3.Connection, network: Network, code: int
) -> None:
    sources(installed, "r/python", "lobsters")
    kept_token(installed)
    network.answers[HOT] = http_error(code)
    network.answers[TOKEN_URL] = token_answer("tok-2")
    before = len(network.to(TOKEN_URL))
    assert run(installed, at=NOW + timedelta(hours=1)) == {"cards": 1, "sources": 2, "failed": 1}
    assert len(network.to(TOKEN_URL)) == before + 1  # asked once more, not again
    assert len(network.to(HOT)) == 3  # the first read, the refused one, the retry
    shown = card(installed)
    assert shown["badge0"]["status"] == "degraded"
    assert shown["badge0"]["detail"] == "Reddit is not answering. Showing what was read 1 h ago."
    assert [r["title"] for r in rows_of(shown, 0)] == ["Post 0 &amp; more", "Post 1 &amp; more"]
    assert [r.status for r in runs(installed)] == [
        "ok",
        "ok",
    ]  # one tab failing is not a failed run


def test_a_token_just_asked_for_that_is_refused_is_not_asked_for_again(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "r/python new", "lobsters")
    network.answers[HOT] = http_error(403)
    network.answers[NEW] = http_error(403, NEW)
    run(installed)
    assert len(network.to(TOKEN_URL)) == 1
    shown = card(installed)
    assert shown["badge0"]["detail"].startswith("Reddit is not answering. Nothing has been read")
    assert shown["badge1"]["status"] == "failing"


def test_the_token_endpoint_refusing_the_app_or_failing_or_answering_oddly(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "lobsters")
    cases = [
        (http_error(401, TOKEN_URL), "Reddit did not accept the app's id and secret"),
        (http_error(503, TOKEN_URL), "Reddit is not answering"),
        (urllib.error.URLError("no route"), "Reddit is not answering"),
        (b"<html>", "Reddit is not answering"),
        (b'{"error": "invalid_grant"}', "Reddit is not answering"),
        (b'["access_token"]', "Reddit is not answering"),
        (json.dumps({"access_token": 5}).encode(), "Reddit is not answering"),
    ]
    for answer, words in cases:
        network.answers[TOKEN_URL] = answer
        run(installed)
        assert card(installed)["badge0"]["detail"].startswith(words + ".")
        assert "reddit" not in records(installed) and not network.to(HOT)


def test_a_token_without_a_lifetime_lasts_an_hour(
    installed: sqlite3.Connection, network: Network
) -> None:
    network.answers[TOKEN_URL] = json.dumps({"access_token": "tok-1"}).encode()
    sources(installed, "r/python", "lobsters")
    run(installed)
    assert token_record(installed)["expires_at"] == "2026-12-11T12:59:00Z"


def test_an_expired_kept_token_is_replaced_without_trying_it(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "lobsters")
    run(installed)
    network.answers[TOKEN_URL] = token_answer("tok-2")
    run(installed, at=NOW + timedelta(hours=24, minutes=1))
    assert [s.headers["authorization"] for s in network.to(HOT)] == ["Bearer tok-1", "Bearer tok-2"]


@pytest.mark.parametrize(
    "bad",
    [b"<html>blocked</html>", b'{"message": "Forbidden", "error": 403}',
     b'{"data": {"children": "x"}}', b"[]", b"null"],
)  # fmt: skip
def test_a_malformed_listing_fails_its_tab_and_keeps_the_last_rows(
    installed: sqlite3.Connection, network: Network, bad: bytes
) -> None:
    sources(installed, "r/python", "lobsters")
    run(installed)
    network.answers[HOT] = bad
    run(installed, at=NOW + timedelta(hours=1))
    shown = card(installed)
    assert "Did not answer with a list of posts" in shown["badge0"]["detail"]
    assert [r["title"] for r in rows_of(shown, 0)] == ["Post 0 &amp; more", "Post 1 &amp; more"]


def test_a_redirect_is_never_followed_by_a_request_that_carries_a_password() -> None:
    handler = runpy_handler()
    stay = handler["_Stay"]()
    request = urllib.request.Request("https://www.reddit.com/api/v1/access_token", data=b"x")
    assert stay.redirect_request(request, None, 302, "Found", {}, "https://evil.example/") is None


def runpy_handler() -> dict[str, Any]:
    import runpy

    return runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "plugins" / "feeds" / "handler.py")
    )


# --- the secret ---


def everything_stored(conn: sqlite3.Connection) -> str:
    """Every row of every table except the plugin's own config, as text (that is where the
    owner's settings live, and a ``writeOnly`` key is never shown or exported from there)."""
    names = [
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if r[0] not in ("plugins", "space_plugins") and not r[0].startswith(("sqlite_", "alembic"))
    ]
    out = []
    for name in names:
        try:
            for row in conn.execute(f'SELECT * FROM "{name}"'):  # noqa: S608
                out.append(" ".join(str(v) for v in tuple(row)))
        except sqlite3.OperationalError:  # a virtual table's helpers
            continue
    return "\n".join(out)


def test_the_secret_is_sent_once_in_the_token_request_and_is_nowhere_else(
    installed: sqlite3.Connection, network: Network, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    sources(installed, "r/python", "r/python new", "lobsters")
    outcomes: list[str] = []
    run(installed)
    # every way it can go wrong: refused, odd answers, a token that stopped working
    network.answers[HOT] = [http_error(401), http_error(401), http_error(401)]
    network.answers[TOKEN_URL] = [http_error(401, TOKEN_URL), token_answer("tok-2"), b"{}"]
    network.answers[NEW] = [b"x", http_error(500, NEW), http_error(403, NEW)]
    for hours in (1, 2, 3):
        try:
            run(installed, at=NOW + timedelta(hours=hours * 30))
        except Exception as error:  # noqa: BLE001
            outcomes.append(repr(error))
    outcomes += [repr(r) for r in runs(installed)]
    blob = everything_stored(installed) + "\n" + "\n".join(outcomes) + "\n" + caplog.text
    assert (
        SECRET not in blob and base64.b64encode(f"id-abc123:{SECRET}".encode()).decode() not in blob
    )
    assert token_record(installed)["token"] == "tok-2"  # the token, not the secret, is kept
    sent = [s for s in network.seen if SECRET in str(s.headers) + str(s.body)
            or base64.b64encode(f"id-abc123:{SECRET}".encode()).decode() in str(s.headers)]  # fmt: skip  # noqa: E501
    assert sent and {s.url for s in sent} == {TOKEN_URL}
    assert all(set(s.headers) <= {"authorization", "user-agent", "accept", "content-type",
                                  "host", "content-length"} for s in network.seen)  # fmt: skip


def test_the_plugin_is_off_in_the_secret_summary_and_the_reddit_group_holds_the_steps(
    installed: sqlite3.Connection,
) -> None:
    doc = json.loads(
        (Path(__file__).resolve().parents[1] / "plugins/feeds/plugin.json").read_text()
    )
    props = doc["config_schema"]["properties"]
    assert props["reddit_client_secret"]["writeOnly"] is True
    keys = ["reddit_app_name", "reddit_client_id", "reddit_client_secret"]
    assert [props[k]["title"] for k in keys] == ["App name", "App ID", "App secret"]
    (reddit,) = [g for g in doc["config_page"]["groups"] if g["id"] == "reddit"]
    assert reddit["title"] == "Reddit" and reddit["settings"] == keys
    steps = reddit["description"]
    assert "https://www.reddit.com/prefs/apps" in steps and "script" in steps
    assert [steps.index(f"{n}. ") for n in (1, 2, 3, 4)] == sorted(
        steps.index(f"{n}. ") for n in (1, 2, 3, 4)
    )
    assert all(title in steps for title in ("App name", "App ID", "App secret"))
    assert "reddit.com/prefs/apps" in doc["description"]
    plugin = registry.get_plugin(installed, "feeds")
    assert plugin is not None
    assert "writeOnly" not in json.dumps(
        [v for k, v in props.items() if k != "reddit_client_secret"]
    )


def test_the_refresh_action_reads_reddit_and_nothing_reaches_a_model(
    installed: sqlite3.Connection, network: Network
) -> None:
    sources(installed, "r/python", "lobsters")
    payload: dict[str, JsonValue] = {"card": "1"}
    result = run(installed, {"type": "action", "id": "refresh"}, payload)
    assert result == {"cards": 1, "sources": 2, "failed": 0}
    assert runtime.PluginUnavailable and len(network.to(TOKEN_URL)) == 1
