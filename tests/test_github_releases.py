"""PPL.4: GitHub releases, a block of the repositories followed and a question in Now when a note
links one.

The repo's real plugin, a real database, the real app and runtime; the only fake is GitHub itself
(``urllib.request.urlopen``), so no test touches the network and none can reach a model.
"""

import email.message
import importlib.util
import io
import json
import socket
import sqlite3
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from glueos import agentic, validation
from glueos.domain import glance, surfaces
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.test_plugins import MakeClient

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "github-releases"
BLOCK = f"plugin:{ID}:releases"
API = "https://api.github.com"
OBJECTS = "/api/v1/objects"
SOLID, N8N, OPENCODE, BROKEN, BARE = (
    "tangency-labs/solidcraft",
    "n8n-io/n8n",
    "anomalyco/opencode",
    "someone/broken",
    "someone/fresh",
)
CRON: dict[str, Any] = {"type": "cron", "expr": "7 * * * *"}

spec = importlib.util.spec_from_file_location(
    "github_releases_handler", PLUGINS / ID / "handler.py"
)
assert spec and spec.loader
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)


def iso(delta: timedelta) -> str:
    return (datetime.now(UTC) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def release(tag: str, body: str, ago: timedelta, **extra: Any) -> dict[str, Any]:
    return {
        "tag_name": tag,
        "name": extra.pop("name", tag),
        "body": body,
        "published_at": iso(ago),
        "html_url": f"https://github.com/x/y/releases/tag/{tag}",
        **extra,
    }


class Response(io.BytesIO):
    def __init__(self, body: Any, etag: str | None) -> None:
        super().__init__(json.dumps(body).encode())
        self.headers = {"ETag": etag} if etag else {}


class GitHub:
    """Stands in for ``urllib.request.urlopen``: a release (and its ETag), a missing one or an
    error per repository, and every request it was asked."""

    def __init__(self) -> None:
        self.by_repo: dict[str, Any] = {}
        self.requests: list[urllib.request.Request] = []

    def put(self, repo: str, answer: Any, etag: str | None = None) -> None:
        self.by_repo[repo.lower()] = (answer, etag or f'W/"{repo}-{id(answer)}"')

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append(request)
        if request.full_url == f"{API}/user":  # the settings page's check of a token
            if request.get_header("Authorization") != "Bearer ghp_secret":
                raise self.error(request, 401)
            return Response({"login": "mario", "id": 1}, None)
        repo = request.full_url.removeprefix(f"{API}/repos/").removesuffix("/releases/latest")
        answer, etag = self.by_repo.get(repo.lower(), (404, None))
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            raise self.error(request, answer)
        if request.get_header("If-none-match") == etag:
            raise self.error(request, 304)
        return Response(answer, etag)

    @staticmethod
    def error(request: urllib.request.Request, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            request.full_url, code, "no", email.message.Message(), io.BytesIO(b"")
        )

    def reads(self, repo: str | None = None) -> int:
        return sum(
            1 for r in self.requests
            if f"/repos/{repo}/" in r.full_url or (repo is None and "/repos/" in r.full_url)
        )  # fmt: skip


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> GitHub:
    fake = GitHub()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("github-releases never reaches a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)
    fake.put(
        SOLID, release("v0.78.0", "## 0.78.0\n\nParametric 3D CAD in Rust", timedelta(hours=21))
    )
    fake.put(N8N, release("n8n@3.7.9", "**API** and [core](https://x.y) fixes", timedelta(hours=5)))
    fake.put(OPENCODE, release("v2.7.0", "Call OpenCode from Code Mode", timedelta(days=2)))
    return fake


@pytest.fixture
async def client(
    conn: sqlite3.Connection,
    github: GitHub,
    make_client: MakeClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    async with make_client() as started:
        yield started


async def enable(client: httpx.AsyncClient, repos: list[str] | None = None, **more: Any) -> None:
    config = {"repositories": repos or [], **more}
    reply = await client.post(f"/api/v1/plugins/{ID}/enable", json={"config": config})
    assert reply.status_code == 200, reply.text  # with what the settings page's check said
    assert reply.json()["check"]["ok"] is True, reply.text


def run(conn: sqlite3.Connection, trigger: dict[str, Any] = CRON, **at: Any) -> Any:
    when = at.get("at") or datetime.now(UTC)
    found, published = runtime.run_plugin(
        conn, ID, trigger, at.get("payload") or {}, plugins_dir=PLUGINS, policy=Policy(), at=when
    )
    runtime.announce(published)
    return found


def surface(conn: sqlite3.Connection, surface_id: str) -> dict[str, dict[str, Any]] | None:
    row = conn.execute(
        "SELECT json(a2ui_components) AS c FROM surfaces WHERE surface_id = ?", (surface_id,)
    ).fetchone()
    return None if row is None else {c["id"]: c for c in json.loads(row["c"])}


def rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    shown = surface(conn, BLOCK)
    assert shown is not None
    return shown["root"]["items"]


def head(conn: sqlite3.Connection, note_id: str) -> dict[str, dict[str, Any]] | None:
    return surface(conn, f"plugin:{ID}:object.head:{note_id}")


def records(conn: sqlite3.Connection, collection: str) -> list[dict[str, Any]]:
    found = conn.execute(
        "SELECT json(data) AS d FROM plugin_records WHERE plugin_id = ? AND collection = ?"
        " ORDER BY rowid",
        (ID, collection),
    )
    return [json.loads(r["d"]) for r in found]


def questions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    found = conn.execute(
        "SELECT node_id, json(proposal) AS p, expires_at, created_at FROM work_nodes"
        " WHERE proposal ->> '$.ask' IS NOT NULL ORDER BY rowid"
    )
    return [
        {**json.loads(r["p"])["ask"], "node_id": r["node_id"], "expires_at": r["expires_at"],
         "created_at": r["created_at"]}
        for r in found
    ]  # fmt: skip


def setting(conn: sqlite3.Connection) -> list[str]:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    return list((plugin.config or {}).get("repositories", []))


async def write(client: httpx.AsyncClient, text: str, title: str = "Mira esto") -> str:
    blocks = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    made = await client.post(OBJECTS, json={"kind": "note", "title": title, "blocks": blocks})
    assert made.status_code == 201, made.text
    return str(made.json()["id"])


async def edit(client: httpx.AsyncClient, note_id: str, text: str) -> None:
    blocks = {"version": 1, "blocks": [{"id": "b1", "type": "markdown", "text": text}]}
    reply = await client.patch(f"{OBJECTS}/{note_id}", json={"blocks": blocks})
    assert reply.status_code == 200, reply.text


async def answer(client: httpx.AsyncClient, node_id: str, value: str) -> None:
    action = {"name": "answer", "surfaceId": glance.GLANCE_ID,
              "context": {"workNodeId": node_id, "value": value}}  # fmt: skip
    reply = await client.post("/api/v1/actions", json={"userAction": {**action}})
    assert reply.status_code == 200, reply.text


async def press(client: httpx.AsyncClient, surface_id: str, name: str, **context: Any) -> Any:
    action = {"name": f"{ID}.{name}", "surfaceId": surface_id, "context": context}
    return await client.post("/api/v1/actions", json={"userAction": action})


# --- shipped ---


def test_the_manifest_is_valid_and_asks_for_what_it_uses() -> None:
    doc = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert doc["mode"] == "deterministic" and doc["entry"] == {"handler": "handler.py"}
    assert sorted(doc["capabilities"]) == [
        "nodes:propose", "objects:read", "records:read", "records:write",
        "surfaces:glance", "surfaces:object.head",
    ]  # fmt: skip
    assert "api.github.com" in doc["description"]
    kinds = [t["type"] for t in doc["triggers"]]
    assert kinds == [
        "cron", "action", "action", "on_ingest", "on_object_saved", "on_answered", "check",
    ]  # fmt: skip
    assert [b["surface_id"] for b in doc["home_blocks"]] == [BLOCK]
    assert doc["config_schema"]["properties"]["token"]["writeOnly"] is True
    assert "token" not in doc["config_schema"].get("required", [])


# --- the words of a release ---


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (
            "## 0.78.0 (2026-12-30)\n\nParametric 3D CAD in Rust: sketch, constraints",
            "Parametric 3D CAD in Rust: sketch, constraints",
        ),
        ("**Fixes** to the [API](https://a.b/c) and `core`", "Fixes to the API and core"),
        ("### Released on 30 Dec 2026\nWrapped 2026", "Wrapped 2026"),
        (
            "<!-- hidden -->\n\n# What's Changed\n* Fix the cache by @ana in https://github.com/a/b/pull/9",
            "Fix the cache",
        ),
        (
            "## [3.7.9](https://x.y/compare) (2026-12-31)\n\n### Bug Fixes\n\n* **core:** keep it",
            "core: keep it",
        ),
        ("![logo](https://x.y/l.png)\n---\n1. First thing", "First thing"),
        ("December 30, 2026 - Patch release: 343 changes", "Patch release: 343 changes"),
    ],
)
def test_the_first_line_is_plain_words(body: str, said: str) -> None:
    assert handler.plain(body, "v1.0.0", "v1.0.0", "2026-12-30T10:00:00Z") == said


@pytest.mark.parametrize(
    ("tag", "repo", "shown"),
    [
        ("v1.2.3", "a/b", "1.2.3"),
        ("V2.0", "a/b", "2.0"),
        ("n8n@3.7.9", "n8n-io/n8n", "3.7.9"),
        ("solidcraft-0.78.0", "tangency-labs/solidcraft", "0.78.0"),
        ("Solidcraft-v0.78.0", "tangency-labs/solidcraft", "0.78.0"),
        ("release-2026-12", "a/b", "release-2026-12"),
        ("nightly", "a/b", "nightly"),
        ("n8n@nightly", "n8n-io/n8n", "n8n@nightly"),
        ("vNext", "a/b", "vNext"),
    ],
)
def test_the_version_is_shown_as_people_write_it(tag: str, repo: str, shown: str) -> None:
    assert handler.version_of(tag, repo) == shown


def test_a_date_that_is_not_the_releases_own_stays_and_an_empty_body_falls_back_to_the_name() -> (
    None
):
    assert handler.plain("Since 2020-01-05 it works", "v1", "v1", "2026-12-30T10:00:00Z") == (
        "Since 2020-01-05 it works"
    )
    assert handler.plain("", "v2.0", "Big Sur", "2026-12-30T10:00:00Z") == "Big Sur"
    assert handler.plain("## v2.0", "v2.0", "v2.0", None) == ""
    assert len(handler.plain("word " * 80, "v1", "v1", None)) <= handler.LINE_MAX


# --- the block ---


async def test_the_block_lists_each_repository_newest_first_with_a_failing_one_marked(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    github.put(BROKEN, 500)
    github.put(BARE, 404)
    await enable(client, [OPENCODE, SOLID, BROKEN, N8N, BARE])
    assert run(conn) == {"done": "Read the releases of 5 repositories, 1 could not be read"}
    shown = rows(conn)
    assert [r["title"] for r in shown] == [
        f"{N8N} · 3.7.9", f"{SOLID} · 0.78.0", f"{OPENCODE} · 2.7.0", BARE, BROKEN
    ]  # newest first, then the repository with no release, then the one that failed  # fmt: skip
    by = {r["title"].split(" · ")[0]: r for r in shown}
    assert by[SOLID]["caption"] == "21 h ago · Parametric 3D CAD in Rust"
    assert by[N8N]["caption"] == "5 h ago · API and core fixes"
    assert by[OPENCODE]["caption"] == "2 d ago · Call OpenCode from Code Mode"
    assert by[SOLID]["address"] == "https://github.com/x/y/releases/tag/v0.78.0"
    assert by[BARE] == {"title": BARE, "caption": "No releases yet"}
    assert by[BROKEN] == {"title": BROKEN, "caption": "GitHub did not answer", "failed": True}
    assert "failed" not in by[SOLID]
    assert "Authorization" not in github.requests[0].headers


async def test_a_token_is_sent_as_a_bearer_and_never_shown(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [SOLID], token="ghp_secret")
    run(conn)
    (read,) = [r for r in github.requests if "/repos/" in r.full_url]
    assert read.get_header("Authorization") == "Bearer ghp_secret"
    assert read.get_header("User-agent").startswith("GlueOS-github-releases")
    assert "ghp_secret" not in json.dumps(surface(conn, BLOCK))
    assert "ghp_secret" not in json.dumps(records(conn, "release"))


async def test_a_second_read_sends_the_etag_and_a_304_keeps_the_row_and_costs_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [SOLID, N8N])
    run(conn)
    first = rows(conn)
    assert records(conn, "budget")[0]["used"] == 2
    assert all(r.get_header("If-none-match") is None for r in github.requests)
    run(conn)
    sent = [r.get_header("If-none-match") for r in github.requests[2:]]
    assert len(sent) == 2 and all(sent)
    assert rows(conn) == first  # a 304 says nothing changed: the same rows
    assert records(conn, "budget")[0]["used"] == 2  # and none of the 60 was spent
    github.put(SOLID, release("v0.79.0", "A newer one", timedelta(hours=1)))
    run(conn)
    assert rows(conn)[0]["title"] == f"{SOLID} · 0.79.0" and records(conn, "budget")[0]["used"] == 3


async def test_a_failure_keeps_what_was_read_before_and_marks_only_its_row(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [SOLID, N8N])
    run(conn)
    github.put(SOLID, urllib.error.URLError("down"))
    run(conn)
    solid = next(r for r in rows(conn) if r["title"].startswith(SOLID))
    assert solid["title"] == f"{SOLID} · 0.78.0" and solid["failed"] is True
    assert solid["caption"] == "GitHub did not answer"
    assert "failed" not in next(r for r in rows(conn) if r["title"].startswith(N8N))
    github.put(SOLID, 401)
    run(conn)
    assert next(r for r in rows(conn) if r["title"].startswith(SOLID))["caption"] == (
        "GitHub did not accept the token"
    )


async def test_without_a_token_the_hour_never_goes_past_its_budget(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [SOLID, N8N, OPENCODE])
    now = datetime.now(UTC)
    ctxless = {"hour": now.strftime("%Y-%m-%dT%H"), "used": handler.HOURLY - 1}
    conn.execute(
        "INSERT INTO plugin_records (id, space_id, plugin_id, collection, data)"
        " SELECT ?, id, ?, 'budget', jsonb(?) FROM spaces LIMIT 1",
        (f"{ID}:budget", ID, json.dumps(ctxless)),
    )
    conn.commit()
    run(conn, at=now)
    assert github.reads() == 1  # one read of the hour was left: the others wait
    limited = [r for r in rows(conn) if r.get("failed")]
    assert len(limited) == 2 and all("limit" in r["caption"] for r in limited)
    run(conn, at=now + timedelta(hours=1))  # a new hour: all of them again
    assert github.reads() == 4
    assert not [r for r in rows(conn) if r.get("failed")]


async def test_a_limit_answer_from_github_is_told_in_words(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    github: GitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await enable(client, [SOLID])

    def limited(request: urllib.request.Request, timeout: float | None = None) -> Any:
        headers = email.message.Message()
        headers["X-RateLimit-Remaining"] = "0"
        raise urllib.error.HTTPError(request.full_url, 403, "no", headers, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", limited)
    run(conn)
    assert rows(conn) == [
        {"title": SOLID, "caption": "GitHub's hourly limit is used up", "failed": True}
    ]


async def test_an_entry_that_is_not_a_repository_says_so_on_its_row(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [SOLID, "https://github.com/n8n-io/n8n.git", "not a repository"])
    run(conn)
    shown = rows(conn)
    assert [r["title"] for r in shown][:2] == [f"{N8N} · 3.7.9", f"{SOLID} · 0.78.0"]
    assert shown[-1] == {
        "title": "not a repository",
        "caption": "Write it as owner/name",
        "failed": True,
    }


async def test_nothing_followed_leaves_no_block(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [SOLID])
    run(conn)
    assert surface(conn, BLOCK) is not None
    await enable(client, [])
    assert run(conn) is None and surface(conn, BLOCK) is None and github.reads() == 1


# --- the question ---


async def test_a_link_in_a_captured_note_asks_once_in_now_with_its_latest_version(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client)
    made = await client.post(
        "/api/v1/ingest", json={"text": f"For the bike rack. github.com/{SOLID}", "kind": "note"}
    )
    assert made.status_code == 201, made.text
    (asked,) = questions(conn)
    assert asked["question"] == f"Follow releases of {SOLID}?\nLatest: 0.78.0, 21 hours ago"
    assert [(o["label"], o["value"]) for o in asked["input"]["options"]] == [
        ("Follow releases", "follow"), ("No", "no")
    ]  # fmt: skip
    expires = datetime.fromisoformat(asked["expires_at"]).timestamp()
    made_at = datetime.fromisoformat(asked["created_at"]).timestamp()
    assert abs((expires - made_at) - 7 * 86400) < 120  # left for seven days
    (kept,) = records(conn, "asked")
    assert kept["repo"] == SOLID and kept["status"] == "pending"
    assert kept["note_id"] == made.json()["object"]["id"] and kept["node_id"] == asked["node_id"]
    assert setting(conn) == []  # nothing is followed until the owner says so


async def test_a_link_added_in_an_edit_asks_too_and_a_second_link_to_it_does_not(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client)
    note = await write(client, "Nothing to follow yet")
    assert questions(conn) == []
    await edit(client, note, f"See https://github.com/{SOLID}/issues/3 and {SOLID}")
    (asked,) = questions(conn)
    assert SOLID in asked["question"]
    await edit(client, note, f"See https://github.com/{SOLID} again, with a word more")
    await write(client, f"Another note, the same repository: github.com/{SOLID.upper()}")
    other = await client.post(
        "/api/v1/ingest", json={"text": f"https://www.github.com/{SOLID}", "kind": "note"}
    )
    assert other.status_code == 201
    assert len(questions(conn)) == 1 and len(records(conn, "asked")) == 1
    assert github.reads(SOLID) == 1  # not even looked up again


async def test_two_repositories_in_one_note_are_two_questions_and_none_for_what_is_followed(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [OPENCODE])
    await write(
        client, f"github.com/{SOLID} github.com/{OPENCODE} github.com/{N8N} github.com/orgs/x"
    )
    assert [q["question"].split("\n")[0] for q in questions(conn)] == [
        f"Follow releases of {SOLID}?",
        f"Follow releases of {N8N}?",
    ]


async def test_a_repository_with_no_release_or_that_fails_is_not_asked_about_yet(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    github.put(BARE, 404)
    github.put(BROKEN, 502)
    await enable(client)
    note = await write(
        client, f"github.com/{BARE} and github.com/{BROKEN} and github.com/nobody/nothing"
    )
    assert questions(conn) == [] and records(conn, "asked") == []
    github.put(BROKEN, release("v1.0.0", "Back", timedelta(minutes=30)))
    await edit(client, note, f"github.com/{BROKEN} is back")  # the next save looks again
    (asked,) = questions(conn)
    assert asked["question"].endswith("Latest: 1.0.0, 30 minutes ago")


async def test_a_note_that_is_not_a_note_or_has_no_link_asks_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client)
    await write(client, "no link here, only github.com and https://github.com/about")
    await client.post(
        OBJECTS, json={"kind": "note", "title": f"github.com/{SOLID}"}
    )  # in the title
    assert len(questions(conn)) == 1
    assert github.reads() == 1


# --- the answers ---


async def test_follow_adds_the_repository_heads_the_note_and_shows_its_row(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [N8N])
    note = await write(client, f"For the rack: github.com/{SOLID}")
    (asked,) = questions(conn)
    await answer(client, asked["node_id"], "follow")
    assert setting(conn) == [N8N, SOLID]
    assert records(conn, "asked")[0]["status"] == "followed"
    assert records(conn, "heads") == [{"repo": SOLID, "note_id": note}]
    card = head(conn, note)
    assert card is not None
    assert card["title"]["text"] == SOLID
    assert card["said"]["text"] == "Following · 0.78.0 ·"
    assert card["when"]["component"] == "Time" and card["when"]["style"] == "relative"
    stop = card["stop"]["action"]["event"]
    assert stop == {"name": f"{ID}.stop", "context": {"repo": SOLID}}
    assert [r["title"] for r in rows(conn)] == [f"{N8N} · 3.7.9", f"{SOLID} · 0.78.0"]
    got = (await client.get(f"{OBJECTS}/{note}")).json()
    assert "github.com/" in json.dumps(got["blocks"]) and ID not in json.dumps(
        got["blocks"]
    )  # words untouched


async def test_no_is_remembered_so_that_repository_is_never_asked_about_again(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client)
    note = await write(client, f"github.com/{SOLID}")
    (asked,) = questions(conn)
    await answer(client, asked["node_id"], "no")
    assert records(conn, "asked")[0]["status"] == "no" and setting(conn) == []
    assert head(conn, note) is None and surface(conn, BLOCK) is None
    await edit(client, note, f"github.com/{SOLID} edited")
    await write(client, f"github.com/{SOLID} in another note")
    assert len(questions(conn)) == 1
    assert github.reads(SOLID) == 1


async def test_stop_on_the_head_unfollows_and_takes_the_head_away(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [N8N])
    note = await write(client, f"github.com/{SOLID}")
    await answer(client, questions(conn)[0]["node_id"], "follow")
    assert head(conn, note) is not None
    reply = await press(client, f"plugin:{ID}:object.head:{note}", "stop", repo=SOLID)
    assert reply.status_code == 200, reply.text
    assert setting(conn) == [N8N]
    assert head(conn, note) is None and records(conn, "heads") == []
    assert [r["title"] for r in rows(conn)] == [f"{N8N} · 3.7.9"]
    await edit(client, note, f"github.com/{SOLID} once more")
    assert len(questions(conn)) == 1  # it was answered about: stopping is not a reason to ask


async def test_stop_from_the_settings_takes_the_head_away_at_the_next_run(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client, [N8N])
    note = await write(client, f"github.com/{SOLID}")
    await answer(client, questions(conn)[0]["node_id"], "follow")
    await enable(client, [N8N])  # the owner took it out of the list on the settings page
    assert head(conn, note) is not None  # nothing runs on saving a setting
    run(conn)
    assert head(conn, note) is None and records(conn, "heads") == []
    assert [r["title"] for r in rows(conn)] == [f"{N8N} · 3.7.9"]


async def test_the_head_follows_the_latest_release_at_each_run(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client)
    note = await write(client, f"github.com/{SOLID}")
    await answer(client, questions(conn)[0]["node_id"], "follow")
    github.put(SOLID, release("v0.80.0", "Newer", timedelta(minutes=5)))
    run(conn)
    card = head(conn, note)
    assert card is not None and card["said"]["text"] == "Following · 0.80.0 ·"


async def test_a_note_whose_head_another_plugin_holds_is_left_alone(
    client: httpx.AsyncClient,
    conn: sqlite3.Connection,
    github: GitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await enable(client)
    note = await write(client, f"github.com/{SOLID}")
    node = questions(conn)[0]["node_id"]
    publish = surfaces.publish_surface

    def taken(conn: sqlite3.Connection, **kwargs: Any) -> Any:
        if kwargs["slot"] == "object.head":
            raise surfaces.HeadTaken(validation.refuse("/head", "held by another plugin").problems)
        return publish(conn, **kwargs)

    monkeypatch.setattr(surfaces, "publish_surface", taken)
    await answer(client, node, "follow")
    assert setting(conn) == [SOLID] and records(conn, "heads") == []  # followed, no head
    assert head(conn, note) is None and len(rows(conn)) == 1


async def test_an_answer_that_is_none_of_ours_does_nothing(
    client: httpx.AsyncClient, conn: sqlite3.Connection, github: GitHub
) -> None:
    await enable(client)
    assert (
        run(conn, {"type": "on_answered"}, payload={"node_id": "nope", "answer": "follow"}) is None
    )
    assert run(conn, {"type": "action", "id": "stop"}, payload={"repo": "nonsense"}) is None
