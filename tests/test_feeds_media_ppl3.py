"""PPL.3: a feed or subreddit may show its rows with a large picture and two lines.

The repo's real ``plugins/`` folder, database and runtime; the only fake is the outbound HTTP call,
as in the other feeds tests. The card is checked against the core's own surface validation, so a
media row that the plugin API of PPL.1 would refuse fails here.
"""

# ruff: noqa: F811 (a fixture imported from the earlier tests is then asked for by name)
import importlib.util
import sqlite3
from pathlib import Path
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
)

PICTURE = "https://cdn.example.com/a.jpg"
OTHER = "https://news.example.org/atom"
NS = 'xmlns:media="http://search.yahoo.com/mrss/"'


def handler() -> Any:
    path = Path(__file__).resolve().parents[1] / "plugins" / "feeds" / "handler.py"
    spec = importlib.util.spec_from_file_location("feeds_handler", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def feed(*items: str) -> bytes:
    body = "".join(
        f"<item><title>Post {n}</title><link>https://e.example/p{n}</link>{x}</item>"
        for n, x in enumerate(items)
    )
    return (
        f'<rss version="2.0" {NS}><channel><title>The Blog</title>{body}</channel></rss>'.encode()
    )


def setup(conn: sqlite3.Connection, *sources: tuple[str, bool | None], **config: Any) -> None:
    """Turn feeds on with these ``(source, large_picture)``; ``None`` leaves the field out."""
    rows = [{"source": s, **({} if on is None else {"large_picture": on})} for s, on in sources]
    registry.enable(conn, "feeds", {"sources": rows, **APP, **config})


def rows(conn: sqlite3.Connection) -> list[list[dict[str, Any]]]:
    """The rows of each tab (or of the one list), the card validated as the core would."""
    components = card(conn)
    assert (
        validation.validate_surface({"slot": "glance", "components": list(components.values())})
        == []
    )
    return [c["items"] for c in components.values() if c["component"] == "List"]


def test_a_feed_switched_on_publishes_media_rows_and_an_item_with_no_picture_stays_ordinary(
    installed: sqlite3.Connection, network: Network
) -> None:
    setup(installed, (f"Blog {BLOG}", True))
    network.answers[BLOG] = feed(
        f'<media:thumbnail url="{PICTURE}"/><description>Stop buying games &amp;amp; sleep.'
        "</description>",
        "<description>No picture here, so no large row.</description>",
        f'<enclosure url="{PICTURE}" type="image/jpeg"/>',  # a picture and nothing to say
    )
    run(installed)
    (listed,) = rows(installed)
    first, second, third = listed
    assert first["layout"] == "media" and first["image"] == {"url": PICTURE}
    assert first["summary"] == "Stop buying games & sleep."
    assert first["address"] == "https://e.example/p0" and first["action"]["label"] == "Keep"
    assert "layout" not in second and "image" not in second and "summary" not in second
    assert third["layout"] == "media" and "summary" not in third  # a picture alone still draws
    assert second["address"] == "https://e.example/p1" and second["action"]["label"] == "Keep"


def test_with_the_switch_off_or_missing_the_rows_are_as_they_were(
    installed: sqlite3.Connection, network: Network
) -> None:
    network.answers[BLOG] = feed(
        f'<media:thumbnail url="{PICTURE}"/><description>Words about it.</description>'
    )
    for state in (False, None):
        setup(installed, (f"Blog {BLOG}", state), card1_pictures=True)
        run(installed)
        ((row,),) = rows(installed)
        assert "layout" not in row and "summary" not in row
        assert row["image"] == {"url": PICTURE}  # today's small picture, from the card's setting
    setup(installed, (f"Blog {BLOG}", False))  # and with no pictures asked for at all
    run(installed)
    ((row,),) = rows(installed)
    assert not {"layout", "image", "summary"} & row.keys()


def test_the_switch_is_per_source_and_stands_for_that_sources_pictures(
    installed: sqlite3.Connection, network: Network
) -> None:
    network.answers[BLOG] = feed(
        f'<media:thumbnail url="{PICTURE}"/><description>One.</description>'
    )
    network.answers[OTHER] = (
        b'<feed xmlns="http://www.w3.org/2005/Atom"><title>N</title><entry><title>E</title>'
        b'<link rel="alternate" href="https://n.example/e"/>'
        b'<link rel="enclosure" type="image/jpeg" href="https://n.example/pic.jpg"/>'
        b"<summary>Atom words.</summary></entry></feed>"
    )
    setup(installed, (f"Blog {BLOG}", True), (OTHER, False))  # the card's pictures setting is off
    run(installed)
    large, small = rows(installed)
    assert large[0]["layout"] == "media" and large[0]["summary"] == "One."
    assert (
        small[0] == {**small[0], **{"title": "E"}}
        and not {"layout", "image", "summary"} & small[0].keys()
    )


def test_a_subreddit_switched_on_uses_its_picture_and_text_and_a_link_post_has_no_summary(
    installed: sqlite3.Connection, network: Network
) -> None:
    setup(installed, ("r/python", True))
    network.answers[HOT] = listing(
        post(
            0,
            title="Tips",
            thumbnail=PICTURE,
            selftext="# Tips\n\nSee [the docs](https://d.example/x) for **details**.",
        ),
        post(1, thumbnail=PICTURE, selftext=""),
        post(2, thumbnail="self", selftext="Text, but no picture."),
    )
    run(installed)
    (listed,) = rows(installed)
    assert listed[0]["layout"] == "media" and listed[0]["summary"] == "See the docs for details."
    assert listed[1]["layout"] == "media" and "summary" not in listed[1]
    assert "layout" not in listed[2] and "image" not in listed[2]


@pytest.mark.parametrize("line", ["hn", "lobsters", "lobsters:rust"])
def test_a_source_without_pictures_ignores_the_switch(
    installed: sqlite3.Connection, network: Network, line: str
) -> None:
    stories = b'[{"title": "A story", "url": "https://l.example/a", "score": 3}]'
    network.answers[HN] = front_page()
    network.answers["https://lobste.rs/hottest.json"] = stories
    network.answers["https://lobste.rs/t/rust.json"] = stories
    setup(installed, (line, True), card1_pictures=True)
    run(installed)
    (listed,) = rows(installed)
    assert listed and all(not {"layout", "image", "summary"} & row.keys() for row in listed)
    assert (
        handler().read_cards({"sources": [{"source": line, "large_picture": True}]})[0]["sources"][
            0
        ]["large"]
        is False
    )


def test_the_summary_stays_in_the_record_so_turning_the_switch_on_needs_no_new_read(
    installed: sqlite3.Connection, network: Network
) -> None:
    network.answers[BLOG] = feed(
        f'<media:thumbnail url="{PICTURE}"/><description>Words about it.</description>'
    )
    setup(installed, (f"Blog {BLOG}", False))
    run(installed)
    assert records(installed)["card1-source1"]["items"][0]["summary"] == "Words about it."
    setup(installed, (f"Blog {BLOG}", True))
    run(installed)
    assert rows(installed)[0][0]["summary"] == "Words about it."


# --- the words ---


@pytest.mark.parametrize(
    ("markup", "title", "expected"),
    [
        ("<p>One <b>two</b></p><p>three</p>", "T", "One two three"),
        ("Fish &amp; chips &#8212; &lt;tasty&gt;", "T", "Fish & chips — <tasty>"),
        ("<style>p{}</style><script>alert(1)</script>Only this", "T", "Only this"),
        ("  lots \n\t of   space  ", "T", "lots of space"),
        ("Nine resolutions: stop buying games", "Nine resolutions", "stop buying games"),
        ("NINE RESOLUTIONS - stop buying games", "Nine resolutions", "stop buying games"),
        ("Gone fishing today", "Go", "Gone fishing today"),  # only a whole leading word is a repeat
        ("Nine resolutions", "Nine resolutions", None),  # nothing left once the title is dropped
        ("", "T", None),
        ("<img src='x.png'/>", "T", None),
        ("<br/>line one<br>line two<p>three</p>", "T", "line one line two three"),
    ],
)
def test_a_description_is_cleaned_to_plain_words(
    markup: str, title: str, expected: str | None
) -> None:
    assert handler()._summary(markup, title) == expected


def test_a_long_description_is_cut_at_280_on_a_word_with_an_ellipsis() -> None:
    words = " ".join(f"word{n:03d}" for n in range(100))  # 800 characters
    out = handler()._summary(f"<p>{words}</p>", "T")
    assert out is not None and len(out) <= 280 and out.endswith("…")
    assert out.removesuffix("…").split()[-1] in words.split()  # no word cut in half
    assert (
        handler()._summary("x" * 400, "T") == "x" * 279 + "…"
    )  # no space to cut at: cut at the limit
    assert handler()._summary("y" * 280, "T") == "y" * 280  # exactly the limit is kept whole


def test_atoms_content_is_read_but_media_content_is_not_mistaken_for_it() -> None:
    mod = handler()
    entry = mod.ET.fromstring(
        '<entry xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">'
        '<media:content url="https://x.example/p.jpg" medium="image"/>'
        '<content type="html">&lt;p&gt;The body&lt;/p&gt;</content></entry>'
    )
    assert mod._summary(mod._describe(entry), "T") == "The body"
    entry = mod.ET.fromstring(
        '<item xmlns:content="http://purl.org/rss/1.0/modules/content/">'
        "<description>Excerpt</description><content:encoded>Whole article</content:encoded></item>"
    )
    assert mod._describe(entry) == "Excerpt"  # the short text first
