"""vocabulary-review's Make a card on a selected word (HLT.2)."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from glueos import agentic
from tests.test_highlights_plugins_hlt2 import TEXT, WORDS, MakeClient, note

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"


class NoModel:
    name = "fake"

    async def run_task(self, **kwargs: Any) -> Any:
        raise AssertionError("Make a card runs no model")


async def test_vocabulary_review_makes_a_card_of_the_selected_word(
    make_client: MakeClient, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agentic, "harness_port", lambda scope: NoModel())
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS)) as client:
        assert (await client.post("/api/v1/plugins/vocabulary-review/enable")).status_code == 204
        plugins = (await client.get("/api/v1/plugins")).json()
        (vocab,) = [p for p in plugins if p["id"] == "vocabulary-review"]
        assert vocab["selection_actions"] == [{"id": "make-card", "label": "Make a card"}]
        n = await note(client, "Er ging langsam nach Hause.\n\n" + TEXT)
        url = "/api/v1/plugins/vocabulary-review/actions/make-card/selection"

        first = await client.post(url, json={"object_id": n["id"], **WORDS})
        second = await client.post(url, json={"object_id": n["id"], **WORDS})
        (listed,) = (await client.get(f"/api/v1/objects/{n['id']}/highlights")).json()

    assert first.status_code == 200, first.text
    assert first.json()["result"] == {"done": "Card made: Dämmerung"}
    assert second.json()["result"] == {"done": "Dämmerung has a card already"}
    (card,) = conn.execute(
        "SELECT id, kind, title, json(blocks) FROM objects WHERE created_by = ?",
        ("plugin:vocabulary-review",),
    ).fetchall()
    assert (card[1], card[2]) == ("vocab.card", "Dämmerung")
    text = json.loads(card[3])["blocks"][0]["text"]
    assert text == "> Die Dämmerung fiel schnell über den stillen See."
    (line,) = listed["outcomes"]
    assert line["actor"] == "plugin:vocabulary-review" and line["object_id"] == card[0]
    assert line["text"] == "Card made: Dämmerung"
