"""PLG.88 (gluos #3125): Donetick's home rows are completed by their ring (the List row's
``check``), not by a Hecha button. The repo's real plugin, database and runtime; only Donetick's
HTTP edge is faked (``urllib.request.build_opener``), answering as the plugin's docstring says
Donetick does."""

import io
import json
import socket
import sqlite3
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import JsonValue

from glueos import validation
from glueos.domain import autonomy
from glueos.plugins import looks, registry, runtime
from glueos.policy import Policy

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID, CLASS, BASE, TOKEN = "donetick", "donetick_chore", "http://donetick.example:2021", "tok-1"
CRON: dict[str, JsonValue] = {"type": "cron", "expr": "*/30 * * * *"}
MADRID = ZoneInfo("Europe/Madrid")
MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


class Response(io.BytesIO):
    def __init__(self, body: Any) -> None:
        super().__init__(json.dumps(body).encode())
        self.status = 200


class FakeDonetick:
    def __init__(self) -> None:
        self.chores: list[dict[str, Any]] = []
        self.sent: list[tuple[str, str]] = []

    def open(self, request: urllib.request.Request, timeout: float | None = None) -> Response:
        path = request.full_url.removeprefix(BASE)
        self.sent.append((request.get_method(), path))
        if path == "/api/v1/chores/":
            return Response({"res": self.chores})
        if path.startswith("/api/v1/chores/history"):
            return Response({"res": []})
        return Response({})


@pytest.fixture
def donetick(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> FakeDonetick:
    fake = FakeDonetick()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: fake)

    def no_network(*args: object) -> None:
        raise AssertionError("tests never open a real connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    registry.enable(conn, ID, {"base_url": BASE, "api_token": TOKEN})
    autonomy.set_tier(conn, CLASS, "auto", Policy())
    return fake


def home_rows(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[Any]]:
    row = conn.execute(
        "SELECT json(a2ui_components) FROM surfaces WHERE surface_id = 'plugin:donetick:today'"
    ).fetchone()
    components = json.loads(row[0])
    (rows,) = [c["items"] for c in components if c["component"] == "List"]
    return rows, components


def test_an_overdue_chore_is_completed_by_its_ring(
    conn: sqlite3.Connection, donetick: FakeDonetick
) -> None:
    three_days_ago = datetime.now(MADRID).date() - timedelta(days=3)
    due = datetime.combine(three_days_ago, datetime.min.time(), MADRID).replace(hour=23, minute=59)
    donetick.chores.append(
        {"id": 7, "name": "Cejas", "nextDueDate": due.astimezone(UTC).isoformat()}
    )

    runtime.run_plugin(conn, ID, CRON, {}, plugins_dir=PLUGINS, policy=Policy())

    rows, components = home_rows(conn)
    assert rows == [
        {
            "title": "Cejas",
            "caption": f"Vencida · {due.day} {MONTHS[due.month - 1]} · 23:59",
            "check": {
                "label": "Marcar como hecha",
                "action": {"event": {"name": "donetick.do", "context": {"id": 7, "name": "Cejas"}}},
            },
            "doneLabel": "Hecha",
        }
    ]
    assert validation.validate_surface({"slot": "glance", "components": components}) == []
    assert looks.of_card("glance", components) == []

    event = rows[0]["check"]["action"]["event"]
    action = {"type": "action", "id": event["name"].removeprefix(f"{ID}.")}
    result, _ = runtime.run_plugin(
        conn, ID, action, event["context"], plugins_dir=PLUGINS, policy=Policy()
    )
    assert result == {"done": "Hecha: «Cejas»."}
    assert ("POST", "/api/v1/chores/7/do") in donetick.sent
