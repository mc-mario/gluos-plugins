"""PLG.74: plugins/tandoor gives the assistant the owner's Tandoor Recipes (find, create, update,
photo, menu) and draws the week's menu on Home.

The repo's real plugin, database, runtime and stdio MCP ``handle``. Only the HTTP edge is faked
(``urllib.request.build_opener``), answering as Tandoor 2's Django REST API does where the plugin
relies on it (cookbook/serializer.py and cookbook/helper/image_processing.py on its develop branch,
read 2026-12-28): ``steps`` and each step's ``ingredients`` are required even when empty, and a
recipe's picture is refused as "Unsupported image type." unless Pillow reads JPEG, PNG, WebP or GIF
of at most 15 megapixels. Nothing here was tried against a real Tandoor.
"""

import base64
import io
import json
import re
import socket
import sqlite3
import urllib.error
import urllib.request
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from pydantic import JsonValue

from glueos import validation
from glueos.domain import autonomy, cmd
from glueos.mcp_tools import list_tools, stdio
from glueos.plugins import registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, CLASS, BASE, TOKEN = "tandoor", "tandoor_recipe", "http://tandoor.example:8080", "tok-123"
UNSUPPORTED = {"error": True, "msg": "Unsupported image type."}
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "0 7 * * *"}


def jpeg(width: int = 800, height: int = 600, *, mpf: bool = False) -> bytes:
    """A JPEG's header as far as its frame, with an MPF segment as iPhones write when asked."""
    app2 = b"\xff\xe2" + (2 + 4 + 8).to_bytes(2, "big") + b"MPF\x00" + b"II*\x00\x08\x00\x00\x00"
    sof = b"\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03"
    sof += b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    return b"\xff\xd8" + (app2 if mpf else b"") + sof + b"\xff\xda\x00\x02pixels\xff\xd9"


def png(width: int, height: int) -> bytes:
    ihdr = width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\x08\x02\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + ihdr + b"crc0"


HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"


def kept_by_tandoor(picture: bytes) -> bool:
    """What Tandoor's handle_image keeps, for the pictures these tests send."""
    if picture.startswith(b"\x89PNG"):
        return int.from_bytes(picture[16:20], "big") * int.from_bytes(picture[20:24], "big") <= (
            15_000_000
        )
    return picture.startswith(b"\xff\xd8\xff") and b"MPF\x00" not in picture  # else Pillow: MPO


class Response(io.BytesIO):
    def __init__(self, status: int, body: bytes) -> None:
        super().__init__(body)
        self.status = status


class FakeTandoor:
    """One Tandoor: its recipes, meal types and menu. ``sent`` holds each request as
    ``(method, path, body)``, the body parsed when it is JSON."""

    def __init__(self) -> None:
        self.recipes: dict[int, dict[str, Any]] = {}
        self.meal_types = [{"id": 1, "name": "Comida"}, {"id": 2, "name": "Cena"}]
        self.plan: list[dict[str, Any]] = []
        self.sent: list[tuple[str, str, Any]] = []
        self.pictures: list[tuple[str, bytes]] = []  # (the part's head, its bytes)

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> Response:
        url = urlsplit(request.full_url)
        assert f"{url.scheme}://{url.netloc}" == BASE
        data = request.data if isinstance(request.data, bytes) else None
        kind = request.get_header("Content-type") or ""
        body = json.loads(data) if data and kind == "application/json" else data
        method = request.get_method()
        self.sent.append((method, url.path, body))
        if request.get_header("Authorization") != f"Token {TOKEN}":
            return self.error(request, 401, {"detail": "Invalid token."})
        status, answer = self.answer(method, url.path, parse_qs(url.query), body, kind)
        if status >= 400:
            return self.error(request, status, answer)
        return Response(status, json.dumps(answer).encode())

    def error(self, request: urllib.request.Request, status: int, answer: Any) -> Response:
        raise urllib.error.HTTPError(
            request.full_url, status, "Error", Message(), io.BytesIO(json.dumps(answer).encode())
        )

    def answer(self, method: str, path: str, query: Any, body: Any, kind: str) -> tuple[int, Any]:
        one = re.fullmatch(r"/api/recipe/(\d+)/", path)
        image = re.fullmatch(r"/api/recipe/(\d+)/image/", path)
        if (method, path) == ("GET", "/api/recipe/"):
            words = query.get("query", [""])[0].lower()
            found = [r for r in self.recipes.values() if words in r["name"].lower()]
            return 200, {"count": len(found), "results": found}
        if (method, path) == ("POST", "/api/recipe/"):
            refused = self.refused_steps(body, partial=False)
            if refused:
                return 400, refused
            made = {"id": 7 + len(self.recipes), "image": None, **body}
            self.recipes[made["id"]] = made
            return 201, made
        if one and method == "GET":
            return (200, self.recipes[int(one[1])]) if int(one[1]) in self.recipes else (404, {})
        if one and method == "PATCH":
            refused = self.refused_steps(body, partial=True)
            if refused:
                return 400, refused
            self.recipes[int(one[1])].update(body)
            return 200, self.recipes[int(one[1])]
        if image and method == "PUT":
            assert kind.startswith("multipart/form-data; boundary=")
            boundary = kind.split("boundary=", 1)[1].encode()
            part = body.split(b"--" + boundary)[1]
            head, picture = part.split(b"\r\n\r\n", 1)
            picture = picture.removesuffix(b"\r\n")
            self.pictures.append((head.decode(), picture))
            if not kept_by_tandoor(picture):
                return 400, UNSUPPORTED
            self.recipes[int(image[1])]["image"] = "/media/recipes/a.jpeg"
            return 200, {"image": "/media/recipes/a.jpeg"}
        if method == "GET" and path == "/api/meal-type/":
            return 200, {"count": len(self.meal_types), "results": self.meal_types}
        if method == "GET" and path.startswith("/api/meal-plan/date/"):
            return 200, self.plan
        if (method, path) == ("POST", "/api/meal-plan/"):
            made = {"id": 50 + len(self.plan), **body}
            self.plan.append(made)
            return 201, made
        return 404, {"detail": "Not found."}

    @staticmethod
    def refused_steps(body: dict[str, Any], *, partial: bool) -> dict[str, Any] | None:
        """DRF's answer to steps Tandoor's serializers would not take."""
        if "steps" not in body:
            return None if partial else {"steps": ["This field is required."]}
        missing = {
            str(n): {"ingredients": ["This field is required."]}
            for n, step in enumerate(body["steps"]) if "ingredients" not in step
        }  # fmt: skip
        return {"steps": missing} if missing else None


@pytest.fixture
def tandoor(monkeypatch: pytest.MonkeyPatch) -> FakeTandoor:
    fake = FakeTandoor()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    return fake


@pytest.fixture
def on(conn: sqlite3.Connection, tandoor: FakeTandoor, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE + "/", "api_token": TOKEN})
    autonomy.set_tier(conn, CLASS, "auto", Policy())


def call(conn: sqlite3.Connection, tool: str, **args: Any) -> Any:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": f"{ID}__{tool}", "arguments": args}}
    answer = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert answer is not None
    text = answer["result"]["content"][0]["text"]
    return text if answer["result"]["isError"] else json.loads(text)


def writes(tandoor: FakeTandoor) -> list[tuple[str, str]]:
    return [(m, p) for m, p, _ in tandoor.sent if m != "GET"]


def test_the_manifest_is_valid_and_the_core_has_it_as_a_vector() -> None:
    from tests.conftest import CORE

    doc = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert validation.validate_manifest(doc) == []
    assert doc["capabilities"] == [
        "external:tandoor_recipe", "objects:read", "records:read", "records:write",
        "surfaces:glance",
    ]  # fmt: skip
    vector = CORE / "schemas" / "vectors" / "plugin-manifest" / "valid" / f"{ID}.json"
    assert json.loads(vector.read_text()) == doc


def test_steps_without_ingredients_are_sent_as_tandoor_requires(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    said = call(conn, "create_recipe", name="Lentejas", steps=["Remojar", "Cocer 40 min"])
    assert said == {
        "done": "Receta «Lentejas» creada en Tandoor con 2 pasos y 0 ingredientes.",
        "created": True,
        "recipe_id": 7,
    }
    (_, _, body), *_ = [s for s in tandoor.sent if s[0] == "POST"]
    assert [step["ingredients"] for step in body["steps"]] == [[], []]


def test_a_recipe_with_neither_steps_nor_ingredients_still_sends_its_steps(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    said = call(conn, "create_recipe", name="Pan de ajo")
    assert said["created"] is True and tandoor.recipes[7]["steps"] == []


def test_ingredients_go_in_the_first_step(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    said = call(conn, "create_recipe", name="Arroz", ingredients=["200 g de arroz", "Sal"],
                steps=["Hervir", "Escurrir"])  # fmt: skip
    assert said["done"] == "Receta «Arroz» creada en Tandoor con 2 pasos y 2 ingredientes."
    first, second = tandoor.recipes[7]["steps"]
    assert [i["original_text"] for i in first["ingredients"]] == ["200 g de arroz", "Sal"]
    assert second["ingredients"] == []


def test_a_note_makes_its_recipe_once(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    from glueos.domain import objects

    blocks = {"version": 1, "blocks": [{"type": "markdown", "text": "Lentejas"}]}
    note = objects.create_object(conn, kind="note", blocks=blocks, actor="human")
    first = call(conn, "create_recipe", name="Lentejas", note_id=note.id)
    again = call(conn, "create_recipe", name="Lentejas", note_id=note.id)
    assert first["created"] is True
    assert again == {"done": "Esa nota ya tiene su receta en Tandoor: «Lentejas».",
                     "created": False, "recipe_id": 7}  # fmt: skip
    assert writes(tandoor) == [("POST", "/api/recipe/")]


def test_new_steps_alone_keep_the_ingredients_and_the_other_way_round(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    call(conn, "create_recipe", name="Arroz", ingredients=["200 g de arroz"], steps=["Hervir"])
    said = call(conn, "update_recipe", recipe_id=7, steps=["Lavar", "Hervir 18 min"])
    assert said["done"] == "Receta actualizada en Tandoor con 2 pasos y 1 ingredientes."
    first, second = tandoor.recipes[7]["steps"]
    assert [i["original_text"] for i in first["ingredients"]] == ["200 g de arroz"]
    assert second["ingredients"] == []
    call(conn, "update_recipe", recipe_id=7, ingredients=["250 g de arroz", "Agua"])
    steps = tandoor.recipes[7]["steps"]
    assert [s["instruction"] for s in steps] == ["Lavar", "Hervir 18 min"]
    assert [i["original_text"] for i in steps[0]["ingredients"]] == ["250 g de arroz", "Agua"]


def test_an_iphone_jpeg_goes_without_its_mpf_segment(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    call(conn, "create_recipe", name="Tarta")
    picture = base64.b64encode(jpeg(4032, 3024, mpf=True)).decode()
    said = call(conn, "set_recipe_image", recipe_id=7, image_base64=picture)
    assert said == {"done": "Foto puesta a la receta en Tandoor.", "image_set": True}
    ((head, sent),) = tandoor.pictures
    assert sent == jpeg(4032, 3024)
    assert 'name="image"; filename="photo.jpg"' in head and "Content-Type: image/jpeg" in head


@pytest.mark.parametrize(
    ("picture", "said"),
    [
        (HEIC, "No he puesto la foto: es una imagen HEIC (la de las fotos del iPhone); Tandoor "
               "solo guarda fotos JPEG, PNG, WebP o GIF."),
        (b"<!doctype html><title>Login</title>", "No he puesto la foto: es una página web, no una "
                                                 "imagen; Tandoor solo guarda fotos JPEG, PNG, "
                                                 "WebP o GIF."),
        (png(6000, 4000), "No he puesto la foto: mide 6000×4000 (24 megapíxeles) y Tandoor no "
                          "guarda fotos de más de 15; mándala más pequeña."),
        (jpeg(5712, 4284), "No he puesto la foto: mide 5712×4284 (24 megapíxeles) y Tandoor no "
                           "guarda fotos de más de 15; mándala más pequeña."),
    ],
)  # fmt: skip
def test_a_picture_tandoor_would_refuse_is_refused_plainly_before_sending(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor, picture: bytes, said: str
) -> None:
    call(conn, "create_recipe", name="Tarta")
    encoded = "data:image/jpeg;base64," + base64.b64encode(picture).decode()
    answer = call(conn, "set_recipe_image", recipe_id=7, image_base64=encoded)
    assert answer == {"done": said, "image_set": False}
    assert tandoor.pictures == []


def test_tandoors_own_refusal_of_a_picture_reads_plainly(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor, monkeypatch: pytest.MonkeyPatch
) -> None:
    call(conn, "create_recipe", name="Tarta")
    monkeypatch.setattr(tandoor, "answer", lambda *args: (400, UNSUPPORTED))
    answer = call(conn, "set_recipe_image", recipe_id=7,
                  image_base64=base64.b64encode(jpeg()).decode())  # fmt: skip
    assert answer.endswith(
        "failed: Tandoor no aceptó la imagen: solo guarda fotos JPEG, PNG, WebP o GIF de hasta 15 "
        "megapíxeles."
    )


def test_a_write_waits_for_the_owners_permission_and_sends_nothing(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    autonomy.set_tier(conn, CLASS, "never", Policy())
    said = call(conn, "create_recipe", name="Lentejas")
    assert said["done_work"] is False and "no tiene permiso para crear recetas" in said["done"]
    assert tandoor.sent == []


def test_reads_find_recipes_and_say_the_meal_types(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    call(conn, "create_recipe", name="Lentejas con chorizo")
    assert call(conn, "status")["meal_types"] == ["Comida", "Cena"]
    found = call(conn, "find_recipes", query="lentejas")
    assert found["recipes"] == [{"id": 7, "name": "Lentejas con chorizo", "servings": None}]


def test_a_meal_goes_on_the_menu_and_the_week_card_shows_it(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    call(conn, "create_recipe", name="Lentejas")
    day = datetime.now(UTC).date().isoformat()
    tandoor.plan.append({"id": 1, "date": day, "meal_type": {"id": 2, "name": "Cena"},
                         "recipe": {"id": 7, "name": "Lentejas"}})  # fmt: skip
    result, _ = runtime.run_plugin(conn, ID, CRON, {}, plugins_dir=PLUGINS, policy=Policy())
    assert result == {"days": 1}
    row = conn.execute(
        "SELECT json(a2ui_components) FROM surfaces WHERE surface_id = 'plugin:tandoor:week'"
    ).fetchone()
    components = json.loads(row[0])
    assert validation.validate_surface({"slot": "glance", "components": components}) == []
    (rows,) = [c["items"] for c in components if c["component"] == "List"]
    assert rows[0]["caption"] == "Cena: Lentejas"


def test_a_refused_token_never_shows_in_what_the_owner_reads(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor
) -> None:
    registry.enable(conn, ID, {"base_url": BASE, "api_token": "wrong-token"})
    said = call(conn, "find_recipes", query="x")
    assert isinstance(said, str) and "Tandoor no aceptó el token" in said
    assert "wrong-token" not in said


def test_the_week_card_leaves_home_when_nothing_is_planned_and_ends_with_its_week(
    conn: sqlite3.Connection, on: None, tandoor: FakeTandoor, monkeypatch: pytest.MonkeyPatch
) -> None:
    madrid = ZoneInfo("Europe/Madrid")
    wednesday = datetime(2026, 12, 30, 8, tzinfo=madrid).astimezone(UTC)

    def cron() -> Any:
        result, _ = runtime.run_plugin(
            conn, ID, CRON, {}, plugins_dir=PLUGINS, policy=Policy(timezone=madrid), at=wednesday
        )
        return result

    def week_card() -> Any:
        return conn.execute(
            "SELECT expires_at FROM surfaces WHERE surface_id = 'plugin:tandoor:week'"
        ).fetchone()

    assert cron() == {"days": 0} and week_card() is None
    tandoor.plan.append({"id": 1, "date": "2026-12-31", "meal_type": {"id": 2, "name": "Cena"},
                         "recipe": {"id": 7, "name": "Lentejas"}})  # fmt: skip
    assert cron() == {"days": 1}
    assert week_card()[0] == "2027-01-03T23:00:00.000Z"  # Monday 00:00 in Madrid
    tandoor.plan.clear()
    assert cron() == {"days": 0} and week_card() is None

    tandoor.plan.append({"id": 2, "date": "2026-12-31", "meal_type": {"id": 2, "name": "Cena"},
                         "recipe": {"id": 7, "name": "Lentejas"}})  # fmt: skip
    cron()

    def down(request: urllib.request.Request, timeout: float | None = None) -> Response:
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(tandoor, "open", down)
    with pytest.raises(Exception):  # noqa: B017, PT011
        cron()
    assert week_card()[0] == "2027-01-03T23:00:00.000Z"  # this week's menu, until the week ends
