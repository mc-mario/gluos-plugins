"""home-chores brings its own field and list (LST.11)."""

from pathlib import Path

from tests.test_plugin_lists_lst11 import MakeClient, lists_made, types

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"


async def test_the_bundled_home_chores_plugin_brings_a_field_and_a_list(
    make_client: MakeClient,
) -> None:
    async with make_client(GLUEOS_PLUGINS_DIR=str(PLUGINS / "examples")) as client:
        assert (await client.post("/api/v1/plugins/home-chores/enable")).status_code == 204
        assert (await types(client))["room"]["kind"] == "choice"
        (made,) = await lists_made(client)
        assert made["title"] == "Around the house"
        added = await client.post(
            "/api/v1/actions",
            json={"userAction": {"name": "home-chores.add-chore", "surfaceId": "core-glance",
                                 "context": {}}},
        )  # fmt: skip
        chore = added.json()["result"]["open"]
        set_room = {"set": {"room": "Garden"}}
        await client.patch(f"/api/v1/objects/{chore}/fields", json=set_room)
        rows = (await client.get(f"/api/v1/objects/{made['id']}/rows")).json()
        assert [(r["label"], r["group"]) for r in rows["rows"]] == [("A chore to do", "Garden")]
