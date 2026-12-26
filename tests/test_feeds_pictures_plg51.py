"""PLG.51: a card of the feeds plugin may show the picture a source itself gives for an item.

The repo's real ``plugins/`` folder, database and runtime; the only fake is the outbound HTTP call
(the PLG.49 fake, which every request goes through), so no test reaches a source, and one that
asked for a picture's address would find none registered and fail: the server never fetches it.
"""

# ruff: noqa: F811 (a fixture imported from the earlier tests is then asked for by name)
import json
import sqlite3
from typing import Any

import pytest

from glueos import validation
from glueos.plugins import registry
from tests.test_feeds_plugin_plg48 import (
    BLOG,
    HN,
    card,
    front_page,
    installed,  # noqa: F401 (a fixture, asked for by name)
    records,
    run,
)  # noqa: F401
from tests.test_feeds_reddit_lobsters_plg49 import (  # noqa: F401
    APP,
    HOT,
    Network,
    listing,
    network,
    post,
    sources,
)

PICTURE = "https://cdn.example.com/a.jpg"
NS = 'xmlns:media="http://search.yahoo.com/mrss/"'


def feed(*items: str, ns: str = NS) -> bytes:
    body = "".join(f"<item><title>Post {n}</title><link>https://e.example/p{n}</link>{x}</item>"
                   for n, x in enumerate(items))  # fmt: skip
    return (
        f'<rss version="2.0" {ns}><channel><title>The Blog</title>{body}</channel></rss>'.encode()
    )


def pictures(conn: sqlite3.Connection, *lines: str, on: bool = True) -> None:
    config: dict[str, Any] = {"sources": [{"source": line} for line in lines]}
    registry.enable(conn, "feeds", {**config, **APP, "card1_pictures": on})


def shown(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    components = card(conn)
    assert (
        validation.validate_surface({"slot": "glance", "components": list(components.values())})
        == []
    )
    listed = [c for c in components.values() if c["component"] == "List"]
    return [r for c in listed for r in c["items"]]


def test_a_reddit_https_thumbnail_goes_on_the_row_and_nothing_is_fetched(
    installed: sqlite3.Connection, network: Network
) -> None:
    pictures(installed, "r/python")
    network.answers[HOT] = listing(post(0, thumbnail=PICTURE), post(1))
    run(installed)
    rows = shown(installed)
    assert rows[0]["image"] == {"url": PICTURE} and "image" not in rows[1]
    assert records(installed)["card1-source1"]["items"][0]["image"] == PICTURE
    # the server asked for the token and the listing, never for the picture
    assert PICTURE not in [s.url for s in network.seen]


@pytest.mark.parametrize(
    "thumbnail",
    ["self", "default", "nsfw", "spoiler", "image", "", None, 7, "http://cdn.example.com/a.jpg",
     "//cdn.example.com/a.jpg", "/a.jpg", "data:image/png;base64,AAAA", "javascript:alert(1)",
     "https://cdn.example.com/a b.jpg", "https://" + "a" * 2050],
)  # fmt: skip
def test_reddits_words_and_any_address_that_is_not_https_are_skipped(
    installed: sqlite3.Connection, network: Network, thumbnail: Any
) -> None:
    pictures(installed, "r/python")
    network.answers[HOT] = listing(post(0, thumbnail=thumbnail))
    run(installed)
    assert "image" not in shown(installed)[0]
    assert "image" not in records(installed)["card1-source1"]["items"][0]


def test_a_feed_gives_its_media_thumbnail_content_or_enclosure_in_that_order(
    installed: sqlite3.Connection, network: Network
) -> None:
    pictures(installed, f"Blog {BLOG}")
    network.answers[BLOG] = feed(
        f'<media:thumbnail url="{PICTURE}"/>'
        '<enclosure url="https://x.example/e.png" type="image/png"/>',
        '<media:content url="https://x.example/c.jpg" medium="image"/>',
        '<media:content url="https://x.example/v.mp4" medium="video"/>'
        '<enclosure url="https://x.example/e.webp" type="image/webp" length="1"/>',
        '<enclosure url="https://x.example/a.mp3" type="audio/mpeg"/>',
        '<media:group><media:content url="https://x.example/g.png" type="image/png"/>'
        "</media:group>",
        '<media:thumbnail url="http://x.example/insecure.png"/>'
        '<media:content url="https://x.example/after.png" type="image/png"/>',
        '<media:thumbnail url="/rel.png"/>',
    )
    run(installed)
    images = [r.get("image", {}).get("url") for r in shown(installed)]
    # items are shown newest first; none has a date, so they keep the feed's order
    assert images == [
        PICTURE,
        "https://x.example/c.jpg",
        "https://x.example/e.webp",
        None,
        "https://x.example/g.png",
        "https://x.example/after.png",
        "https://example.com/rel.png",  # a relative address is read against the feed's
    ]


def test_an_atom_enclosure_link_and_a_relative_https_address_are_read_against_the_feed(
    installed: sqlite3.Connection, network: Network
) -> None:
    atom = (
        b'<feed xmlns="http://www.w3.org/2005/Atom"><title>N</title><entry><title>E</title>'
        b'<link rel="alternate" href="https://n.example/e"/>'
        b'<link rel="enclosure" type="image/jpeg" href="/pic.jpg"/></entry></feed>'
    )
    atom_address = "https://n.example/atom"
    pictures(installed, atom_address)
    network.answers[atom_address] = atom
    run(installed)
    assert shown(installed)[0]["image"] == {"url": "https://n.example/pic.jpg"}


def test_pictures_are_per_card_and_off_by_default(
    installed: sqlite3.Connection, network: Network
) -> None:
    pictures(installed, "r/python", on=False)
    network.answers[HOT] = listing(post(0, thumbnail=PICTURE))
    run(installed)
    assert "image" not in shown(installed)[0]
    # the address was kept with the item, so turning the setting on shows it at the next publish
    assert records(installed)["card1-source1"]["items"][0]["image"] == PICTURE
    pictures(installed, "r/python")
    run(installed)
    assert shown(installed)[0]["image"] == {"url": PICTURE}


def test_hacker_news_and_lobsters_have_no_picture(
    installed: sqlite3.Connection, network: Network
) -> None:
    network.answers[HN] = front_page()
    pictures(installed, "hn", "lobsters")
    run(installed)
    components = card(installed)
    assert not any("image" in r for c in components.values() for r in c.get("items", []))


def test_the_settings_line_says_who_loads_the_pictures() -> None:
    from pathlib import Path

    manifest = json.loads((Path(__file__).parents[1] / "plugins/feeds/plugin.json").read_text())
    field = manifest["config_schema"]["properties"]["card1_pictures"]  # the one card (WEB.167)
    assert field["type"] == "boolean" and field["default"] is False
    assert "browser loads each picture from the source's own servers" in field["description"]
