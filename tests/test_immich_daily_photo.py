"""PLG.16: the immich-daily-photo example plugin.

The repo's real ``plugins/`` folder, database, blob root, app and Huey; the only fake is the
outbound HTTP call to Immich (``urllib.request.urlopen``), so no test touches the network.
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
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from pydantic import JsonValue

from glueos import agentic, validation
from glueos.domain.glance import GLANCE_ID
from glueos.plugins import health as health_mod
from glueos.plugins import registry, runtime
from glueos.policy import Policy
from glueos.schemas import RunRow
from tests.conftest import enable_unchecked
from tests.test_plugin_rescan import fire

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "immich-daily-photo"
FOLDER = PLUGINS / ID
SURFACE = f"plugin:{ID}:today"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "0 7 * * *"}
REFRESH: dict[str, JsonValue] = {"type": "action", "id": "refresh"}
BASE = "https://photos.example.test"
ALBUM = "6f1c2a3b-4d5e-4f60-8a7b-9c0d1e2f3a4b"
KEY = "k3y-Sup3rSecret-ImmichToken-0042"
CONFIG: dict[str, JsonValue] = {"base_url": BASE + "/", "album_id": ALBUM, "api_key": KEY}
DAY = datetime(2026, 12, 8, 9, 30, tzinfo=UTC)
JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + bytes(range(200))
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + bytes(64)


def asset(n: int, taken: str, kind: str = "IMAGE", **extra: Any) -> dict[str, Any]:
    """An Immich AssetResponseDto, trimmed to what the plugin reads plus some noise."""
    return {
        "id": f"{n:08d}-0000-4000-8000-000000000000",
        "type": kind,
        "localDateTime": f"{taken}T10:20:30.000Z",
        "fileCreatedAt": f"{taken}T09:20:30.000Z",
        "isTrashed": False,
        "visibility": "timeline",
        "originalFileName": f"IMG_{n}.HEIC",
        "originalPath": f"/upload/IMG_{n}.HEIC",
        "exifInfo": {"description": "", "dateTimeOriginal": f"{taken}T09:20:30.000Z"},
        **extra,
    }


def asset_id(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000000000"


ALBUM_ITEMS = [asset(1, "2021-03-02"), asset(2, "2019-12-08"), asset(3, "2024-07-15")]


def sent(request: urllib.request.Request) -> Any:
    """The JSON body a request carried."""
    assert isinstance(request.data, bytes)
    return json.loads(request.data)


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, url: str, status: int = 200, length: int | None = None):
        super().__init__(body)
        self.status, self.url = status, url
        self.headers = email.message.Message()
        self.headers["Content-Length"] = str(len(body) if length is None else length)

    def geturl(self) -> str:
        return self.url


class FakeImmich:
    """Stands in for ``urllib.request.urlopen`` against one Immich server: answers the album
    search from ``items`` (``pages`` at a time) and the preview from ``photo``; any reply may be
    replaced by an exception, raw bytes or a whole ``FakeResponse``."""

    def __init__(self) -> None:
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float | None] = []
        self.items: list[dict[str, Any]] = list(ALBUM_ITEMS)
        self.per_page = 1000
        self.search: Any = None  # overrides the search answer
        self.photo: Any = JPEG
        self.albums: Any = [{"id": ALBUM, "albumName": "Holidays", "assetCount": 3}]  # PST.12

    def __call__(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.requests.append(request)
        self.timeouts.append(timeout)
        url = urlsplit(request.full_url)
        assert (url.scheme, url.netloc) == ("https", "photos.example.test")
        if url.path == "/api/search/metadata":
            reply = self.search if self.search is not None else self.page(request)
        elif url.path == "/api/albums":
            reply = self.albums
        else:
            assert url.path.startswith("/api/assets/") and url.path.endswith("/thumbnail")
            reply = self.photo
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, FakeResponse):
            return reply
        body = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        return FakeResponse(body, request.full_url)

    def page(self, request: urllib.request.Request) -> dict[str, Any]:
        page = sent(request)["page"]
        start = (page - 1) * self.per_page
        chunk = self.items[start : start + self.per_page]
        more = start + self.per_page < len(self.items)
        return {"albums": {"items": [], "count": 0, "total": 0, "facets": [], "nextPage": None},
                "assets": {"items": chunk, "count": len(chunk), "total": len(self.items),
                           "facets": [], "nextPage": str(page + 1) if more else None}}  # fmt: skip

    def previews(self) -> list[str]:
        return [
            urlsplit(r.full_url).path.split("/")[3]
            for r in self.requests
            if "/thumbnail" in r.full_url
        ]


@pytest.fixture(autouse=True)
def blob_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "blobs"
    monkeypatch.setenv("GLUEOS_BLOBS", str(root))
    return root


@pytest.fixture
def immich(monkeypatch: pytest.MonkeyPatch) -> FakeImmich:
    fake = FakeImmich()
    monkeypatch.setattr(urllib.request, "urlopen", fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("immich-daily-photo must never reach a model")

    monkeypatch.setattr(agentic, "harness_port", refuse)
    monkeypatch.setattr(agentic, "reflex_port", refuse)


@pytest.fixture
def installed(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, no_model: None
) -> sqlite3.Connection:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    for found in registry.discover(PLUGINS):
        registry.install(conn, found)
    return conn


def run(
    conn: sqlite3.Connection,
    at: datetime = DAY,
    trigger: dict[str, JsonValue] = REFRESH,
    policy: Policy | None = None,
) -> Any:
    result, published = runtime.run_plugin(
        conn, ID, trigger, {}, plugins_dir=PLUGINS, policy=policy or Policy(), at=at
    )
    runtime.announce(published)
    return result


def card(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT slot, producer, json(a2ui_components) AS components, expires_at"
        " FROM surfaces WHERE surface_id = ?",
        (SURFACE,),
    ).fetchone()
    if row is None:
        return None
    found = dict(row)
    found["components"] = json.loads(found["components"])
    return found


def glance_card(conn: sqlite3.Connection) -> dict[str, Any]:
    found = card(conn)
    assert found is not None
    (glance,) = [c for c in found["components"] if c["component"] == "GlanceCard"]
    return glance


def image_card(conn: sqlite3.Connection) -> dict[str, Any]:
    found = card(conn)
    assert found is not None
    (img,) = [c for c in found["components"] if c["component"] == "Image"]
    return img


def files(blob_root: Path) -> list[str]:
    folder = blob_root / "plugins" / ID
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def health(conn: sqlite3.Connection) -> health_mod.PluginHealth:
    return health_mod.plugin_health(conn, ID)


def last_error(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)).fetchone()
    assert row is not None and row[0]
    return row[0]


def runs(conn: sqlite3.Connection) -> list[RunRow]:
    return [RunRow.model_validate(dict(r)) for r in conn.execute("SELECT * FROM runs")]


def stored_text(conn: sqlite3.Connection) -> str:
    """Every stored row as text, except the plugins table, the one place the key belongs."""
    return "\n".join(
        line
        for line in conn.iterdump()
        if not line.startswith(('INSERT INTO "plugins"', 'INSERT INTO "space_plugins"'))
    )


# --- the shipped example ---


def test_the_repo_ships_a_valid_deterministic_example_with_a_write_only_key() -> None:
    assert ID in [m["id"] for m in registry.discover(PLUGINS)]
    assert sorted(p.name for p in FOLDER.iterdir() if not p.name.startswith(("_", "."))) == [
        "handler.py",
        "plugin.json",
    ]  # no prompt.md: nothing here could ever be a model's task
    doc = json.loads((FOLDER / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert doc["mode"] == "deterministic"
    assert doc["capabilities"] == [
        "surfaces:glance",
        "files:write",
        "records:read",
        "records:write",
    ]
    assert doc["config_schema"]["properties"]["api_key"]["writeOnly"] is True
    assert "glueos" not in (FOLDER / "handler.py").read_text()  # talks to the core only via ctx


async def test_an_example_installs_disabled_and_hides_the_key(
    make_client: Any, immich: FakeImmich, no_model: None, blob_root: Path
) -> None:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        listed = {p["id"]: p for p in (await client.get("/api/v1/plugins")).json()}
        assert listed[ID]["enabled"] is False and listed[ID]["actions"] == ["refresh"]
        assert listed[ID]["secret_fields"] == ["api_key"]
        await client.post(f"/api/v1/plugins/{ID}/enable", json={"config": CONFIG})
        envelope = {"userAction": {"name": f"{ID}.refresh", "surfaceId": GLANCE_ID, "context": {}}}
        reply = await client.post("/api/v1/actions", json=envelope)
        cards = (await client.get("/api/v1/surfaces?slot=glance")).json()
        (mine,) = [c for c in cards if c["surface_id"] == SURFACE]
        (photo,) = [c for c in mine["a2ui_components"] if c["component"] == "Image"]
        served = await client.get(photo["url"])
        blueprint = (await client.get("/api/v1/blueprint")).text
        listed_again = (await client.get("/api/v1/plugins")).text
    assert reply.status_code == 200 and reply.json()["result"]["downloaded"] is True
    assert served.status_code == 200 and served.content == JPEG
    assert served.headers["content-type"] == "image/jpeg"
    assert KEY not in blueprint and KEY not in listed_again and KEY not in json.dumps(cards)


# --- the plugin ---


def test_cron_tick_keeps_the_photo_and_publishes_one_glance_card(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path
) -> None:
    fire(ID, plugins_dir=PLUGINS)  # disabled: no call, no card
    assert immich.requests == [] and card(installed) is None
    registry.enable(installed, ID, CONFIG)
    fire(ID, plugins_dir=PLUGINS)
    search, preview = immich.requests
    assert all(t is not None and 0 < t <= 10 for t in immich.timeouts)
    assert search.full_url == f"{BASE}/api/search/metadata" and search.get_method() == "POST"
    assert sent(search) == {"albumIds": [ALBUM], "type": "IMAGE", "withExif": True,
                                       "size": 250, "page": 1}  # fmt: skip
    assert search.get_header("Content-type") == "application/json"
    assert urlsplit(preview.full_url).path.startswith("/api/assets/")
    assert parse_qs(urlsplit(preview.full_url).query) == {"size": ["preview"]}
    for request in immich.requests:  # the key goes in its header, never on a redirect
        assert request.unredirected_hdrs == {"X-api-key": KEY}
        assert KEY not in request.full_url
        # its own User-Agent: proxies and Cloudflare often refuse urllib's default with a 403
        assert request.get_header("User-agent") == f"GlueOS-{ID}/0.1.1"
    published = card(installed)
    assert published and (published["slot"], published["producer"]) == ("glance", f"plugin:{ID}")
    today = datetime.now(UTC).date()
    (stored,) = files(blob_root)
    assert stored.startswith(f"photo-{today.isoformat()}-") and stored.endswith(".jpg")
    assert (blob_root / "plugins" / ID / stored).read_bytes() == JPEG
    assert image_card(installed)["url"] == f"/api/v1/plugins/{ID}/files/{stored}"
    assert [(r.tier, r.trigger, r.status) for r in runs(installed)] == [("det", "cron", "ok")]
    assert health(installed).state == "ok"
    assert KEY not in stored_text(installed) and KEY not in stored


def test_on_this_day_wins_and_the_card_says_when(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path
) -> None:
    immich.items.append(asset(4, "2019-12-08", exifInfo={"description": "  Snow on\nthe roof "}))
    registry.enable(installed, ID, CONFIG)
    assert run(installed) == {"configured": True, "date": "2026-12-08", "photo": asset_id(2),
                              "downloaded": True}  # fmt: skip
    # two from 8 December 2019: the date picks among them, the same one all day
    assert immich.previews() == [asset_id(2)]
    (stored,) = files(blob_root)
    assert stored == "photo-2026-12-08-00000002.jpg"
    assert image_card(installed) == {
        "id": "photo",
        "component": "Image",
        "url": f"/api/v1/plugins/{ID}/files/{stored}",
        "description": "A photo from your Immich album, taken on 8 December 2019.",
        "caption": "On this day 7 years ago · 8 December 2019",
        "fit": "cover",
        "refresh": {"event": {"name": f"{ID}.refresh"}},
    }
    published = card(installed)
    assert published and published["expires_at"] == "2026-12-09T00:00:00.000Z"


def test_immichs_own_description_is_the_image_description(
    installed: sqlite3.Connection, immich: FakeImmich
) -> None:
    immich.items = [asset(9, "2023-12-08", exifInfo={"description": "  Snow on\nthe roof "})]
    registry.enable(installed, ID, CONFIG)
    run(installed)
    photo = image_card(installed)
    assert (photo["caption"], photo["description"]) == (
        "On this day 3 years ago · 8 December 2023",
        "Snow on the roof",
    )


def test_without_one_from_this_day_the_date_picks_a_photo_and_the_next_day_another(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path
) -> None:
    immich.items = [asset(1, "2021-03-02"), asset(3, "2024-07-15"), asset(5, "2026-12-08"),
                    asset(6, "2020-01-01")]  # fmt: skip  # today, but this year: not "on this day"
    ordered = sorted(immich.items, key=lambda a: (a["localDateTime"], a["id"]))
    registry.enable(installed, ID, CONFIG)
    picks = []
    for offset in range(3):
        day = DAY + timedelta(days=offset)
        immich.items.reverse()  # the order Immich answers in does not matter
        run(installed, day)
        picks.append(immich.previews()[-1])
        expected = ordered[day.date().toordinal() % len(ordered)]["id"]
        assert picks[-1] == expected
        assert image_card(installed)["caption"].startswith("Photo of the day ·")
    assert picks[0] != picks[1] != picks[2]


def test_a_later_tick_the_same_day_downloads_nothing_and_the_next_day_replaces_the_file(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path
) -> None:
    registry.enable(installed, ID, CONFIG)
    run(installed, DAY, CRON)
    first = files(blob_root)
    before = image_card(installed)
    calls = len(immich.requests)
    assert run(installed, DAY + timedelta(hours=5)) == {
        "configured": True, "date": "2026-12-08", "photo": asset_id(2), "downloaded": False
    }  # fmt: skip
    assert len(immich.requests) == calls  # not even the album was asked again
    assert files(blob_root) == first and image_card(installed) == before
    run(installed, DAY + timedelta(days=1), CRON)
    (second,) = files(blob_root)
    assert second != first[0] and second.startswith("photo-2026-12-09-")
    assert image_card(installed)["url"].endswith(second)
    assert health(installed).state == "ok"


def test_a_new_album_the_same_day_is_fetched_again(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path
) -> None:
    registry.enable(installed, ID, CONFIG)
    run(installed)
    immich.items = [asset(7, "2018-12-08")]
    registry.enable(installed, ID, {**CONFIG, "album_id": ALBUM.replace("6f", "7a", 1)})
    run(installed)
    assert immich.previews() == [asset_id(2), asset_id(7)]
    assert files(blob_root) == ["photo-2026-12-08-00000007.jpg"]  # a new address, not a reused one


def test_the_day_follows_the_configured_timezone(
    installed: sqlite3.Connection, immich: FakeImmich
) -> None:
    registry.enable(installed, ID, CONFIG)
    late = datetime(2026, 12, 8, 23, 30, tzinfo=UTC)  # already 9 December in Madrid
    assert run(installed, late, policy=Policy(timezone=ZoneInfo("Europe/Madrid")))["date"] == (
        "2026-12-09"
    )
    published = card(installed)
    assert published and published["expires_at"] == "2026-12-09T23:00:00.000Z"


def test_videos_trashed_and_hidden_assets_are_skipped(
    installed: sqlite3.Connection, immich: FakeImmich
) -> None:
    immich.items = [asset(2, "2019-12-08", "VIDEO"), asset(3, "2018-12-08", isTrashed=True),
                    asset(4, "2017-12-08", visibility="locked"), asset(5, "nonsense"),
                    {"id": "../../admin", "type": "IMAGE", "localDateTime": "2016-12-08T00:00:00Z"},
                    asset(8, "2022-05-05")]  # fmt: skip
    registry.enable(installed, ID, CONFIG)
    run(installed)
    assert immich.previews() == [asset_id(8)]


@pytest.mark.parametrize("items", [[], [asset(2, "2019-12-08", "VIDEO")]], ids=["empty", "videos"])
def test_an_album_without_photos_leaves_home_until_it_has_one_and_is_not_a_failure(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path, items: list[Any]
) -> None:
    registry.enable(installed, ID, CONFIG)
    run(installed)  # a photo first: its file goes once the album is empty
    photos = immich.items
    immich.items = items
    assert run(installed, DAY + timedelta(days=1))["photo"] is None
    assert card(installed) is None
    assert files(blob_root) == [] and immich.previews() == [asset_id(2)]
    assert health(installed).state == "ok"
    immich.items = photos
    assert run(installed, DAY + timedelta(days=2))["photo"] is not None
    assert image_card(installed)["url"].startswith(f"/api/v1/plugins/{ID}/files/photo-")


def test_a_large_album_is_read_page_by_page(
    installed: sqlite3.Connection, immich: FakeImmich
) -> None:
    immich.per_page = 2
    immich.items = [asset(n, f"20{10 + n}-06-01") for n in range(1, 6)] + [asset(9, "2015-12-08")]
    registry.enable(installed, ID, CONFIG)
    run(installed)
    pages = [sent(r)["page"] for r in immich.requests if r.data is not None]
    assert pages == [1, 2, 3] and immich.previews() == [asset_id(9)]


def test_no_config_means_no_network_call_and_a_card_that_says_what_to_set(
    installed: sqlite3.Connection, immich: FakeImmich
) -> None:
    enable_unchecked(installed, ID, {})  # saved before the manifest required these
    assert run(installed) == {"configured": False}
    assert immich.requests == []
    glance = glance_card(installed)
    assert glance["title"] == "Choose an Immich album" and "Settings" in glance["body"]
    assert health(installed).state == "ok"


@pytest.mark.parametrize(
    "config",
    [
        {"base_url": BASE},  # half set
        {**CONFIG, "api_key": ""},
        {**CONFIG, "api_key": "   "},
        {**CONFIG, "api_key": 42},
        {**CONFIG, "base_url": "ftp://photos.example.test"},
        {**CONFIG, "base_url": "https://user:pw@photos.example.test"},
        {**CONFIG, "base_url": "https://photos.example.test/?x=1"},
        {**CONFIG, "album_id": "../users"},
    ],
)
def test_a_bad_config_fails_plainly_without_a_network_call_or_the_key(
    installed: sqlite3.Connection, immich: FakeImmich, config: dict[str, Any]
) -> None:
    enable_unchecked(installed, ID, config)  # enable refuses it; a manifest change does not
    with pytest.raises(ValueError, match="config"):
        run(installed)
    assert immich.requests == [] and card(installed) is None
    state = health(installed)
    assert state.state == "failed" and KEY not in last_error(installed)


def http_error(code: int, body: bytes | None = None) -> urllib.error.HTTPError:
    fp = io.BytesIO(body) if body is not None else None
    return urllib.error.HTTPError(f"{BASE}/api", code, "Error", email.message.Message(), fp)


def immich_error(code: int, message: Any) -> urllib.error.HTTPError:
    """Immich's own error body, as its NestJS exception filter writes it."""
    error = {"message": message, "error": "Forbidden", "statusCode": code,
             "correlationId": "abc123"}  # fmt: skip
    return http_error(code, json.dumps(error).encode())


@pytest.mark.parametrize(
    ("where", "failure", "said"),
    [
        ("search", immich_error(403, "Missing required permission: album.read"),
         "Immich album search (POST /api/search/metadata) answered HTTP 403: "
         "Missing required permission: album.read"),
        ("preview", immich_error(403, "Missing required permission: asset.view"),
         "Immich photo preview (GET /api/assets/<id>/thumbnail) answered HTTP 403: "
         "Missing required permission: asset.view"),
        ("search", immich_error(400, ["size must not be greater than 1000", 7]),
         "answered HTTP 400: size must not be greater than 1000"),
        ("search", http_error(403, b"<html><title>Attention Required! | Cloudflare</title></html>"),
         "album search (POST /api/search/metadata) answered HTTP 403 without Immich's own error, "
         "so a proxy in front of Immich likely refused it"),
        ("preview", http_error(403), "photo preview (GET /api/assets/<id>/thumbnail) answered "
         "HTTP 403 without Immich's own error"),
        ("search", immich_error(401, f"Invalid API key {KEY}"),
         "album search (POST /api/search/metadata) answered HTTP 401"),
        ("search", TimeoutError("timed out"), "album search (POST /api/search/metadata) failed: "
         "TimeoutError"),
        ("preview", urllib.error.URLError(ConnectionRefusedError("refused")),
         "photo preview (GET /api/assets/<id>/thumbnail) failed: ConnectionRefusedError"),
    ],
)  # fmt: skip
def test_a_refusal_names_the_step_and_immichs_reason_but_never_the_key(
    installed: sqlite3.Connection, immich: FakeImmich, where: str, failure: Any, said: str
) -> None:
    registry.enable(installed, ID, CONFIG)
    setattr(immich, where if where == "search" else "photo", failure)
    with pytest.raises(RuntimeError) as raised:
        run(installed)
    error = last_error(installed)
    assert said in str(raised.value) and said in error
    assert KEY not in error and BASE not in error and ALBUM not in error
    assert "html" not in error.lower() and "correlation" not in error
    assert [r.status for r in runs(installed)] == ["error"]


SEARCH_FAILURES: list[Any] = [
    TimeoutError("timed out"),
    http_error(500),
    http_error(401),
    urllib.error.URLError("no route"),
    b"<html>not json</html>",
    {"assets": {"items": "nope"}},
    {"assets": {"items": [], "nextPage": "1"}},  # a page that never advances
    FakeResponse(b"{}", f"{BASE}/api/search/metadata", status=204),
    FakeResponse(b"{}", "https://elsewhere.example/api/search/metadata"),  # redirected away
    FakeResponse(b"{}", f"{BASE}/api/search/metadata", length=5 * 1024 * 1024),
]
PREVIEW_FAILURES: list[Any] = [
    TimeoutError("timed out"),
    http_error(500),
    HEIC,
    b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    b"",
    b"\xff\xd8\xff" + bytes(5 * 1024 * 1024),  # one byte over the 5 MB limit
    FakeResponse(JPEG, f"{BASE}/x", length=6 * 1024 * 1024),  # refused before reading
]


@pytest.mark.parametrize(
    ("where", "failure"),
    [("search", f) for f in SEARCH_FAILURES] + [("preview", f) for f in PREVIEW_FAILURES],
)
def test_a_failing_immich_degrades_health_and_keeps_the_previous_card(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path, where: str, failure: Any
) -> None:
    registry.enable(installed, ID, CONFIG)
    run(installed)
    before, kept = card(installed), files(blob_root)
    setattr(immich, where if where == "search" else "photo", failure)
    with pytest.raises(Exception):  # noqa: B017 - any failure, as long as it is recorded
        run(installed, DAY + timedelta(days=1), CRON)
    assert card(installed) == before and files(blob_root) == kept
    state = health(installed)
    assert state.state == "failed" and state.since is not None
    assert KEY not in last_error(installed) and KEY not in stored_text(installed)
    assert [(r.tier, r.status) for r in runs(installed)][-1][0] == "det"
    # the next tick is the retry: nothing ran again on its own
    assert len([r for r in immich.requests if r.data is not None]) == 2


def test_recovery_clears_the_degraded_state(
    installed: sqlite3.Connection, immich: FakeImmich, blob_root: Path
) -> None:
    registry.enable(installed, ID, CONFIG)
    immich.photo = HEIC
    with pytest.raises(ValueError, match="not a JPEG"):
        run(installed)
    assert health(installed).state == "failed" and files(blob_root) == []
    immich.photo = WEBP
    run(installed)
    assert health(installed).state == "ok"
    (stored,) = files(blob_root)
    assert stored.endswith(".webp")


def test_every_run_is_deterministic_with_no_model_call(
    installed: sqlite3.Connection, immich: FakeImmich
) -> None:
    registry.enable(installed, ID, CONFIG)
    run(installed, DAY, CRON)
    run(installed, DAY, REFRESH)
    immich.search = TimeoutError("timed out")
    with pytest.raises(RuntimeError, match="TimeoutError"):
        run(installed, DAY + timedelta(days=1), CRON)
    assert {r.tier for r in runs(installed)} == {"det"}  # never s1 (reflex) or s2 (harness)
