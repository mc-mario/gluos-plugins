"""PLG.17: the sparky-meal-button example plugin.

The repo's real ``plugins/`` folder, database, blob folder, app and Huey (inline). A photo is
captured through ``POST /api/v1/ingest``, the plugin's ``on_ingest`` puts a card on it and the
button is pressed through ``POST /api/v1/actions``. The only fake is the outbound HTTP call to
SparkyFitness (``urllib.request.OpenerDirector.open``); a real socket connect fails the test.
"""

import asyncio
import email.message
import io
import json
import re
import socket
import sqlite3
import urllib.error
import urllib.request
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import JsonValue

from glueos import agentic, db, validation
from glueos.plugins import health as health_mod
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from tests.conftest import enable_unchecked

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "sparky-meal-button"
FOLDER = PLUGINS / "examples" / ID
CLASS = "sparky_post"
KEY = "sk-" + "k3y" * 30  # long and unique, so a leak anywhere is found by a plain search
CONFIG: dict[str, JsonValue] = {
    "base_url": "https://fitness.example/",
    "api_key": KEY,
    "meal_type": "lunch",
}
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
WAV = b"RIFF$\x00\x00\x00WAVEfmt " + bytes(40)
MEAL_ID = "0b0f6c5e-8f4e-4d1a-9a52-3c3c9c1f0a11"
ANSWERED: dict[str, JsonValue] = {"type": "on_approval_decided"}
OPEN_POLICY = Policy(quiet_start=time(0), quiet_end=time(0), daily_ceiling=50)
Maker = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


@dataclass
class Sent:
    url: str
    method: str
    headers: dict[str, str]
    body: bytes
    timeout: float | None
    redirects_off: bool


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int) -> None:
        super().__init__(body)
        self.status = status


class FakeSparky:
    """Stands in for SparkyFitness: answers the two meal calls, or fails as told.

    ``fail`` (any call) or ``fail_image`` (only the photo upload) is an exception to raise or an
    HTTP status to answer with.
    """

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.fail: BaseException | int | None = None
        self.fail_image: BaseException | int | None = None
        self.answer: bytes | None = None  # a body for the meal call instead of a good one

    def open(self, opener: Any, request: urllib.request.Request, timeout: float | None) -> Any:
        assert isinstance(request, urllib.request.Request)
        assert request.data is None or isinstance(request.data, bytes)
        self.sent.append(
            Sent(
                url=request.full_url,
                method=request.get_method(),
                headers={k.lower(): v for k, v in request.header_items()},
                body=request.data or b"",
                timeout=timeout,
                redirects_off=any(type(h).__name__ == "NoRedirect" for h in opener.handlers),
            )
        )
        image = request.full_url.endswith("/image")
        failure = self.fail if self.fail is not None else (self.fail_image if image else None)
        if isinstance(failure, BaseException):
            raise failure
        if isinstance(failure, int):
            raise urllib.error.HTTPError(
                request.full_url, failure, "no", email.message.Message(), io.BytesIO(b"{}")
            )
        if self.answer is not None:
            return FakeResponse(self.answer, 201)
        if image:
            return FakeResponse(json.dumps({"id": MEAL_ID, "images": ["x.png"]}).encode(), 200)
        return FakeResponse(json.dumps({"id": MEAL_ID, "name": "Meal photo"}).encode(), 201)

    def meals(self) -> list[dict[str, Any]]:
        return [json.loads(s.body) for s in self.sent if s.url.endswith("/food-entry-meals")]

    def photos(self) -> list[Sent]:
        return [s for s in self.sent if s.url.endswith("/image")]


@pytest.fixture
def sparky(monkeypatch: pytest.MonkeyPatch) -> FakeSparky:
    fake = FakeSparky()

    def fake_open(self: Any, request: Any, data: Any = None, timeout: Any = None) -> Any:
        return fake.open(self, request, timeout)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture(autouse=True)
def no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("sparky-meal-button must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)


@pytest.fixture
async def client(
    make_client: Maker, tmp_path: Path, sparky: FakeSparky
) -> AsyncIterator[httpx.AsyncClient]:
    env = {"GLUEOS_PLUGINS_DIR": str(PLUGINS), "GLUEOS_BLOBS": str(tmp_path / "blobs"),
           "GLUEOS_QUIET_HOURS": "00:00-00:00", "GLUEOS_DAILY_CEILING": "50"}  # fmt: skip
    async with make_client(**env) as c:
        yield c


@pytest.fixture
def sql(client: httpx.AsyncClient, db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = db.connect(db_path)
    yield conn
    conn.close()


async def enable(client: httpx.AsyncClient, config: dict[str, JsonValue] = CONFIG) -> None:
    reply = await client.post(f"/api/v1/plugins/{ID}/enable", json={"config": config})
    assert reply.status_code == 204, reply.text


async def tier(client: httpx.AsyncClient, value: str) -> None:
    reply = await client.put(f"/api/v1/autonomy/{CLASS}", json={"tier": value})
    assert reply.status_code == 200, reply.text


@dataclass
class Capture:
    object_id: str
    attachment_id: str
    created_at: str


async def capture(
    client: httpx.AsyncClient, text: str = "lunch", data: bytes = PNG, mime: str = "image/png"
) -> Capture:
    reply = await client.post(
        "/api/v1/ingest", data={"text": text}, files={"file": ("meal.bin", data, mime)}
    )
    assert reply.status_code == 201, reply.text
    body = reply.json()
    (att,) = body["attachments"]
    return Capture(body["object"]["id"], att["id"], att["created_at"])


def surface_id(object_id: str) -> str:
    return f"plugin:{ID}:timeline_card:{object_id}"


def card(sql: sqlite3.Connection, object_id: str) -> dict[str, Any] | None:
    row = sql.execute(
        "SELECT slot, producer, target_object_id, json(a2ui_components) FROM surfaces"
        " WHERE surface_id = ?",
        (surface_id(object_id),),
    ).fetchone()
    if row is None:
        return None
    assert tuple(row)[:3] == ("timeline_card", f"plugin:{ID}", object_id)
    root, glance = json.loads(row[3])
    assert root == {"id": "root", "component": "Column", "children": ["meal"]}
    return glance  # type: ignore[no-any-return]


def title(sql: sqlite3.Connection, shot: Capture) -> str:
    found = card(sql, shot.object_id)
    assert found is not None
    return str(found["title"])


def buttons(sql: sqlite3.Connection, shot: Capture) -> list[str]:
    found = card(sql, shot.object_id)
    assert found is not None
    for action in found.get("actions", []):
        event = action["action"]["event"]
        assert event == {
            "name": f"{ID}.log_meal",
            "context": {"objectId": shot.object_id, "attachmentId": shot.attachment_id},
        }
    return [a["label"] for a in found.get("actions", [])]


async def press(client: httpx.AsyncClient, shot: Capture, **context: JsonValue) -> httpx.Response:
    ctx: dict[str, JsonValue] = {"objectId": shot.object_id, "attachmentId": shot.attachment_id}
    envelope = {"userAction": {"name": f"{ID}.log_meal", "surfaceId": surface_id(shot.object_id),
                               "context": {**ctx, **context}}}  # fmt: skip
    return await client.post("/api/v1/actions", json=envelope)


async def rerun(db_path: Path) -> JsonValue:
    """One more ``on_approval_decided`` run (a late or repeated event), on a worker thread with its
    own connection, as Huey runs it."""

    def go() -> JsonValue:
        conn = db.connect(db_path)
        try:
            result, _ = runtime.run_plugin(
                conn, ID, ANSWERED, {}, plugins_dir=PLUGINS, policy=OPEN_POLICY
            )
            return result
        finally:
            conn.close()

    return await asyncio.to_thread(go)


def nodes(sql: sqlite3.Connection) -> list[tuple[str, str]]:
    return [
        tuple(r)
        for r in sql.execute(
            "SELECT node_id, status FROM work_nodes WHERE actor = ? ORDER BY created_at",
            (f"plugin:{ID}",),
        )
    ]  # type: ignore[misc]


def health(sql: sqlite3.Connection) -> str:
    return health_mod.plugin_health(sql, ID).state


def stored_text(sql: sqlite3.Connection) -> str:
    """Every value of every table but ``plugins`` and ``space_plugins`` (config, key included)."""
    out: list[str] = []
    tables = [r[0] for r in sql.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        if table in ("plugins", "space_plugins") or table.startswith("sqlite_"):
            continue
        for row in sql.execute(f'SELECT * FROM "{table}"'):
            for value in tuple(row):
                text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
                out.append(str(text))
    return "\n".join(out)


def expected_meal(created_at: str) -> tuple[str, str, str]:
    """The diary day, time and meal of a photo taken at ``created_at`` on this server's clock."""
    taken = datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone()
    hour = taken.hour
    meal = (
        "breakfast" if 5 <= hour < 11 else "lunch" if 11 <= hour < 16
        else "dinner" if 18 <= hour < 23 else "snacks"
    )  # fmt: skip
    return taken.date().isoformat(), taken.strftime("%H:%M"), meal


# --- the example ---


def test_the_repo_ships_it_as_a_valid_deterministic_example() -> None:
    ids = [m["id"] for m in registry.discover(PLUGINS)]
    assert ID in ids and len(ids) == len(set(ids))
    assert sorted(p.name for p in FOLDER.iterdir() if not p.name.startswith(("_", "."))) == [
        "handler.py",
        "plugin.json",
    ]  # no prompt.md: nothing here could ever be a model's task
    doc = json.loads((FOLDER / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert doc["mode"] == "deterministic"
    assert sorted(doc["capabilities"]) == [
        "external:sparky_post", "objects:read", "records:read", "records:write",
        "surfaces:timeline_card",
    ]  # fmt: skip
    assert doc["config_schema"]["properties"]["api_key"]["writeOnly"] is True
    source = (FOLDER / "handler.py").read_text()
    assert not re.search(r"^\s*(import|from)\s+glueos", source, re.M)  # the core only via ctx


async def test_it_installs_disabled_and_hides_the_key(client: httpx.AsyncClient) -> None:
    listed = {p["id"]: p for p in (await client.get("/api/v1/plugins")).json()}
    assert listed[ID]["enabled"] is False and listed[ID]["actions"] == ["log_meal"]
    assert listed[ID]["secret_fields"] == ["api_key"]
    await enable(client)
    blueprint = (await client.get("/api/v1/blueprint")).text
    assert KEY not in blueprint and "fitness.example" in blueprint


# --- the card ---


async def test_only_a_photo_capture_gets_a_card(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client)
    shot = await capture(client)
    text = (await client.post("/api/v1/ingest", json={"text": "no photo"})).json()["object"]
    voice = await capture(client, data=WAV, mime="audio/wav")
    avif = await capture(client, data=b"\x00\x00\x00\x1cftypavif" + bytes(64), mime="image/avif")
    assert card(sql, shot.object_id) == {
        "id": "meal",
        "component": "GlanceCard",
        "title": "Log this photo as a meal",
        "body": f"It goes to SparkyFitness for {day(shot)}, as lunch.",
        "actions": [{"label": "Log meal", "action": {"event": {
            "name": f"{ID}.log_meal",
            "context": {"objectId": shot.object_id, "attachmentId": shot.attachment_id},
        }}}],
    }  # fmt: skip
    for other in (text["id"], voice.object_id, avif.object_id):  # SparkyFitness takes no AVIF
        assert card(sql, other) is None
    assert sparky.sent == [] and health(sql) == "ok"
    listed = (await client.get("/api/v1/surfaces?slot=timeline_card")).json()
    assert [s["target_object_id"] for s in listed] == [shot.object_id]


def day(shot: Capture) -> str:
    taken = datetime.fromisoformat(shot.created_at.replace("Z", "+00:00")).astimezone()
    return f"{taken:%A} {taken.day} {taken:%B}"


async def test_unset_config_says_what_to_set_and_sends_nothing(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client, {})
    await tier(client, "auto")
    shot = await capture(client)
    found = card(sql, shot.object_id)
    assert found and found["title"] == "Set up SparkyFitness to log this meal"
    assert found["body"] == "Add your SparkyFitness address and API key in Settings, under Plugins."
    reply = await press(client, shot)
    assert reply.status_code == 200 and reply.json()["result"] == {"state": "unset"}
    await enable(client, {"base_url": "https://fitness.example"})  # still no key
    assert (await press(client, shot)).json()["result"] == {"state": "unset"}
    assert sparky.sent == []
    await enable(client)  # now set: the same button logs it
    assert (await press(client, shot)).json()["result"] == {"state": "logged"}
    assert len(sparky.sent) == 2


@pytest.mark.parametrize(
    "config",
    [
        {**CONFIG, "base_url": "ftp://fitness.example"},
        {**CONFIG, "base_url": "https://"},
        {**CONFIG, "meal_type": "brunch"},
        {**CONFIG, "api_key": "two\nlines"},
    ],
)
async def test_a_bad_config_fails_without_sending_or_naming_the_key(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, config: dict[str, Any]
) -> None:
    await enable(client)
    shot = await capture(client)
    enable_unchecked(sql, ID, config)  # enable refuses it; a manifest change does not
    await tier(client, "auto")
    assert (await press(client, shot)).status_code == 502
    assert sparky.sent == [] and health(sql) == "failed"
    assert KEY not in stored_text(sql)


# --- allow ---


async def test_allow_sends_the_exact_photo_with_the_key_and_confirms(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    reply = await press(client, shot)
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"plugin_id": ID, "result": {"state": "logged"}, "queued": False}
    first, second = sparky.sent
    for sent in (first, second):
        assert urlsplit(sent.url).netloc == "fitness.example"  # the only host it talks to
        assert sent.method == "POST" and sent.headers["x-api-key"] == KEY
        assert sent.timeout is not None and 0 < sent.timeout <= 10
        assert sent.redirects_off  # a redirect could carry the key elsewhere
        assert KEY not in sent.url
    assert first.url == "https://fitness.example/api/food-entry-meals"
    assert first.headers["content-type"] == "application/json"
    entry_date, entry_time, _ = expected_meal(shot.created_at)
    client_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"glueos:{ID}:{shot.attachment_id}"))
    assert json.loads(first.body) == {
        "name": "Meal photo", "meal_type": "lunch", "entry_date": entry_date,
        "entry_time": entry_time, "foods": [], "client_id": client_id,
    }  # fmt: skip
    assert second.url == f"https://fitness.example/api/food-entry-meals/{MEAL_ID}/image"
    kind, _, boundary = second.headers["content-type"].partition("; boundary=")
    assert kind == "multipart/form-data" and boundary
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="images"; filename="meal.png"'
        "\r\nContent-Type: image/png\r\n\r\n"
    ).encode()
    assert second.body == head + PNG + f"\r\n--{boundary}--\r\n".encode()
    found = card(sql, shot.object_id)
    assert found == {
        "id": "meal", "component": "GlanceCard", "title": "Logged to SparkyFitness",
        "body": f"Added to your diary for {day(shot)}, as lunch.",
    }  # fmt: skip
    assert nodes(sql) == [] and health(sql) == "ok"
    (meal,) = [json.loads(r[0]) for r in sql.execute(
        "SELECT json(data) FROM plugin_records WHERE plugin_id = ? AND collection = 'meals'", (ID,)
    )]  # fmt: skip
    assert meal["state"] == "logged" and meal["sparky_meal_id"] == MEAL_ID
    assert KEY not in stored_text(sql)


async def test_a_second_press_posts_nothing_more(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    first, again = await press(client, shot), await press(client, shot)
    assert first.json()["result"] == again.json()["result"] == {"state": "logged"}
    await rerun(sql_path(sql))
    assert len(sparky.meals()) == 1 and len(sparky.photos()) == 1
    assert title(sql, shot) == "Logged to SparkyFitness"


def sql_path(sql: sqlite3.Connection) -> Path:
    (_, _, file), *_ = sql.execute("PRAGMA database_list").fetchall()
    return Path(file)


async def test_meal_type_follows_the_time_of_the_photo_when_unset(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client, {k: v for k, v in CONFIG.items() if k != "meal_type"})
    await tier(client, "auto")
    shot = await capture(client)
    await press(client, shot)
    (meal,) = sparky.meals()
    assert meal["meal_type"] == expected_meal(shot.created_at)[2]


# --- ask (the default) ---


async def test_ask_waits_for_approval_then_approving_sends_once(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await tier(client, "approved_only")
    await enable(client)
    shot = await capture(client)
    reply = await press(client, shot)
    assert reply.status_code == 200 and reply.json()["result"] == {"state": "waiting"}
    assert sparky.sent == []
    assert title(sql, shot) == "Waiting for your approval" and buttons(sql, shot) == []
    (node, status), = nodes(sql)  # fmt: skip
    assert status in ("proposed", "open")
    summary = sql.execute(
        "SELECT o.title FROM work_nodes n JOIN objects o ON o.id = n.object_id WHERE n.node_id = ?",
        (node,),
    ).fetchone()[0]
    assert summary == f"Send a meal photo to SparkyFitness for {day(shot)}, as lunch"
    assert (await press(client, shot)).json()["result"] == {"state": "waiting"}  # same request
    assert await rerun(db_path) == {"sent": 0} and len(nodes(sql)) == 1  # still pending
    assert sparky.sent == []
    assert (await client.post(f"/api/v1/nodes/{node}/ok")).status_code == 200
    assert len(sparky.meals()) == 1 and len(sparky.photos()) == 1  # sent by the decision's run
    assert title(sql, shot) == "Logged to SparkyFitness"
    assert await rerun(db_path) == {"sent": 0}  # a repeated event sends nothing more
    assert (await press(client, shot)).json()["result"] == {"state": "logged"}
    assert len(sparky.sent) == 2 and len(nodes(sql)) == 1 and health(sql) == "ok"


async def test_a_press_after_approval_sends_nothing_more(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await tier(client, "approved_only")
    await enable(client)
    shot = await capture(client)
    await press(client, shot)
    ((node, _),) = nodes(sql)
    await client.post(f"/api/v1/nodes/{node}/ok")
    assert (await press(client, shot)).json()["result"] == {"state": "logged"}
    assert await rerun(db_path) == {"sent": 0}
    assert len(sparky.sent) == 2


async def test_dismissed_offers_the_button_again(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await tier(client, "approved_only")
    await enable(client)
    shot = await capture(client)
    await press(client, shot)
    ((node, _),) = nodes(sql)
    assert (await client.post(f"/api/v1/nodes/{node}/archive")).status_code == 200
    assert title(sql, shot) == "Log this photo as a meal" and buttons(sql, shot) == ["Log meal"]
    assert await rerun(db_path) == {"sent": 0}
    assert sparky.sent == []
    assert (await press(client, shot)).json()["result"] == {"state": "waiting"}  # asks anew
    assert len(nodes(sql)) == 2


# --- deny ---


async def test_never_sends_nothing_and_says_so(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await enable(client)
    await tier(client, "never")
    shot = await capture(client)
    assert (await press(client, shot)).json()["result"] == {"state": "denied"}
    found = card(sql, shot.object_id)
    assert found and found["title"] == "Not sent to SparkyFitness"
    assert found["body"] == "Sending photos to SparkyFitness is turned off in your settings."
    assert buttons(sql, shot) == ["Log meal"]
    assert sparky.sent == [] and nodes(sql) == [] and health(sql) == "ok"


async def test_an_approval_after_sending_was_turned_off_sends_nothing(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await tier(client, "approved_only")
    await enable(client)
    shot = await capture(client)
    await press(client, shot)
    ((node, _),) = nodes(sql)
    await tier(client, "never")
    assert (await client.post(f"/api/v1/nodes/{node}/ok")).status_code == 200
    assert title(sql, shot) == "Not sent to SparkyFitness" and sparky.sent == []
    assert await rerun(db_path) == {"sent": 0}


# --- failures ---

FAILURES: list[tuple[Any, str]] = [
    (500, "SparkyFitness answered with an error (500)."),
    (401, "SparkyFitness did not accept the API key. Check it in Settings, under Plugins."),
    (302, "SparkyFitness sent this request elsewhere. Check its address in Settings."),
    (TimeoutError("timed out"), "SparkyFitness did not answer in time."),
    (urllib.error.URLError(TimeoutError()), "SparkyFitness did not answer in time."),
    (urllib.error.URLError(ConnectionRefusedError()), "SparkyFitness could not be reached."),
]


@pytest.mark.parametrize(("failure", "said"), FAILURES)
async def test_a_failed_send_shows_on_the_card_degrades_health_and_can_be_retried(
    client: httpx.AsyncClient,
    sql: sqlite3.Connection,
    sparky: FakeSparky,
    caplog: pytest.LogCaptureFixture,
    failure: Any,
    said: str,
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    sparky.fail = failure
    reply = await press(client, shot)
    assert reply.status_code == 502
    assert len(sparky.sent) == 1  # tried once, never again on its own
    found = card(sql, shot.object_id)
    assert found and (found["title"], found["body"]) == ("Could not log this meal", said)
    assert buttons(sql, shot) == ["Try again"]
    assert health(sql) == "failed"
    assert KEY not in stored_text(sql) and KEY not in caplog.text
    sparky.fail = None
    assert (await press(client, shot)).json()["result"] == {"state": "logged"}
    assert title(sql, shot) == "Logged to SparkyFitness" and health(sql) == "ok"


async def test_a_failed_photo_upload_retries_into_the_same_meal(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    sparky.fail_image = 503
    assert (await press(client, shot)).status_code == 502
    assert title(sql, shot) == "Could not log this meal"
    sparky.fail_image = None
    await press(client, shot)
    first, second = sparky.meals()
    assert first["client_id"] == second["client_id"]  # SparkyFitness answers with the same meal
    assert len(sparky.photos()) == 2 and title(sql, shot) == "Logged to SparkyFitness"


@pytest.mark.parametrize("answer", [b"<html>", b"[]", json.dumps({"id": "../admin"}).encode()])
async def test_an_odd_answer_is_a_failure_and_nothing_else_is_sent(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, answer: bytes
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    sparky.answer = answer
    assert (await press(client, shot)).status_code == 502
    assert len(sparky.sent) == 1  # never the photo upload, never a path built from the answer
    found = card(sql, shot.object_id)
    assert found and found["body"] == (
        "SparkyFitness gave an answer this plugin does not understand."
    )


async def test_an_approved_send_that_fails_is_retried_without_asking_again(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await tier(client, "approved_only")
    await enable(client)
    shot = await capture(client)
    await press(client, shot)
    ((node, _),) = nodes(sql)
    sparky.fail = TimeoutError("timed out")
    assert (await client.post(f"/api/v1/nodes/{node}/ok")).status_code == 200  # the decision
    assert title(sql, shot) == "Could not log this meal" and health(sql) == "failed"
    assert await rerun(db_path) == {"sent": 0}  # the request is closed: no silent retry
    assert len(sparky.sent) == 1
    sparky.fail = None
    assert (await press(client, shot)).json()["result"] == {"state": "logged"}
    assert len(nodes(sql)) == 1 and len(sparky.meals()) == 2


async def test_a_photo_too_large_for_sparkyfitness_is_never_sent(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client)
    await tier(client, "auto")
    big = PNG + bytes(9 * 1024 * 1024)
    shot = await capture(client, data=big)
    assert (await press(client, shot)).status_code == 502
    found = card(sql, shot.object_id)
    assert found and found["body"] == "The photo is over 9 MB, more than SparkyFitness takes."
    assert buttons(sql, shot) == [] and sparky.sent == []  # trying again cannot help


async def test_a_photo_whose_file_is_gone_is_never_sent(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, tmp_path: Path
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    for blob in (tmp_path / "blobs").rglob(f"{shot.attachment_id}*"):
        blob.unlink()
    assert (await press(client, shot)).status_code == 502
    found = card(sql, shot.object_id)
    assert found and found["body"] == "The photo is no longer stored here."
    assert sparky.sent == []


# --- forged presses ---


async def test_a_forged_press_sends_nothing(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client)
    await tier(client, "auto")
    shot = await capture(client)
    other = await capture(client, text="dinner")
    voice = await capture(client, data=WAV, mime="audio/wav")
    before = card(sql, shot.object_id)
    forged: list[dict[str, JsonValue]] = [
        {"attachmentId": other.attachment_id},  # another capture's photo
        {"attachmentId": voice.attachment_id},  # not a photo
        {"objectId": voice.object_id, "attachmentId": voice.attachment_id},
        {"objectId": None},
        {"attachmentId": "../../etc/passwd"},
        {"attachmentId": "x" * 65},
    ]
    for context in forged:
        assert (await press(client, shot, **context)).status_code == 502, context
    envelope = {"userAction": {"name": f"{ID}.log_meal", "surfaceId": surface_id(shot.object_id),
                               "context": {}}}  # fmt: skip
    assert (await client.post("/api/v1/actions", json=envelope)).status_code == 502
    assert sparky.sent == [] and card(sql, shot.object_id) == before
    meals = sql.execute(
        "SELECT count(*) FROM plugin_records WHERE plugin_id = ? AND collection = 'meals'", (ID,)
    ).fetchone()[0]
    assert meals == 2  # only the two photo captures' own cards


async def test_no_run_ever_reaches_a_model(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky, db_path: Path
) -> None:
    await tier(client, "approved_only")
    await enable(client)
    shot = await capture(client)
    await press(client, shot)
    ((node, _),) = nodes(sql)
    await client.post(f"/api/v1/nodes/{node}/ok")
    tiers = {r[0] for r in sql.execute("SELECT tier FROM runs WHERE plugin_id = ?", (ID,))}
    assert tiers == {"det"}  # never s1 (reflex) or s2 (harness)
    triggers = sorted({r[0] for r in sql.execute("SELECT trigger FROM runs WHERE plugin_id = ?",
                                                (ID,))})  # fmt: skip
    assert triggers == ["action:log_meal", "on_approval_decided", "on_ingest"]


async def test_with_a_tag_only_a_photo_captured_with_it_gets_a_card(
    client: httpx.AsyncClient, sql: sqlite3.Connection, sparky: FakeSparky
) -> None:
    await enable(client, {**CONFIG, "tag": "meal"})
    tagged = await capture(client, text="Paella #Meal")
    plain = await capture(client, text="Paella")
    other = await capture(client, text="Paella #mealprep")
    assert title(sql, tagged) == "Log this photo as a meal"
    assert card(sql, plain.object_id) is None and card(sql, other.object_id) is None
    assert sparky.sent == [] and health(sql) == "ok"
