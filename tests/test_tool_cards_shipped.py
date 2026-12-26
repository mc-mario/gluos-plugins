"""Floppy's record and plan leave the film's live card in the note they acted on (FST.11).

Only the harness and Floppy's HTTP edge are faked."""
# ruff: noqa: F811 (the fixtures imported from the other tests are the arguments of these)

import json
import sqlite3

import httpx
import pytest

from glueos.domain import autonomy, plugin_blocks, surfaces
from glueos.policy import Policy
from tests.test_capture_run import FakeHarness, harness, ingest  # noqa: F401
from tests.test_floppy_card_plg61 import THREE, Shelf, shelf  # noqa: F401
from tests.test_floppy_card_plg61 import client as floppy_client  # noqa: F401
from tests.test_floppy_plugin import CLASS as FLOPPY_CLASS
from tests.test_floppy_plugin import consumption, state
from tests.test_plugin_undo_plg64 import activity, press, stored, undos
from tests.test_tool_cards_fst11 import SAID, blocks, cards

DUNE = {"kind": "film", "title": "Dune 3", "catalog_title": "Dune: Part Three"}


@pytest.mark.parametrize("tool", ["record", "plan"])
async def test_floppys_record_and_plan_leave_the_films_live_card(
    floppy_client: httpx.AsyncClient, conn: sqlite3.Connection, harness: FakeHarness, tool: str
) -> None:
    harness.plan = [(f"floppy__{tool}", DUNE | ({"rating": 9} if tool == "record" else {}))]
    note_id = str((await ingest(floppy_client, SAID))["id"])
    (card,) = cards(await blocks(floppy_client, note_id))
    assert (card["view"], card["label"], card["params"]) == ("card", "Dune: Part Three", THREE)
    (drawn,) = surfaces.list_surfaces(conn, slot=plugin_blocks.SLOT, target_object_id=note_id)
    said = json.dumps(drawn.a2ui_components)
    assert ("9 / 10" if tool == "record" else "On your list") in said


async def test_floppy_leaves_it_for_a_film_already_recorded_and_not_when_refused(
    floppy_client: httpx.AsyncClient, conn: sqlite3.Connection, harness: FakeHarness, shelf: Shelf
) -> None:
    shelf.states["d3"] = state(consumption(3, score=9.0))
    harness.plan = [("floppy__record", DUNE)]
    note_id = str((await ingest(floppy_client, SAID))["id"])
    assert "already marked" in stored(conn, note_id)[0]["text"]
    assert len(cards(await blocks(floppy_client, note_id))) == 1

    autonomy.set_tier(conn, FLOPPY_CLASS, "never", Policy())
    refused = str((await ingest(floppy_client, SAID))["id"])
    assert cards(await blocks(floppy_client, refused)) == []


async def test_undo_of_floppys_record_takes_its_card_out(
    floppy_client: httpx.AsyncClient, harness: FakeHarness, shelf: Shelf
) -> None:
    shelf.states["d3"] = state(consumption(0))  # on the list: the entry record then changes
    harness.plan = [("floppy__record", DUNE | {"rating": 9})]
    note_id = str((await ingest(floppy_client, SAID))["id"])
    (action,) = undos(await activity(floppy_client, note_id))
    assert (await press(floppy_client, action)).status_code == 200
    assert cards(await blocks(floppy_client, note_id)) == []
