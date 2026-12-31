"""The sources of the PPL.3 visual check: two feeds with pictures, one without a switch.

    python3 stub.py <port>

``/polygon.xml`` (RSS, ``media:content``), ``/rps.xml`` (Atom, an image enclosure, one entry with no
picture) and ``/selfhosted.xml`` (RSS, ``media:thumbnail``). Pictures are named
``https://pics.stub.test/<name>.svg``: the plugin only takes https pictures and the stub is plain
http, so ``steps.json`` swaps those addresses for gradients in the page it shoots.
Dates are relative to now, so the rows say "1 h", "2 h"...
"""

import sys
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from xml.sax.saxutils import escape

PIC = "https://pics.stub.test/{}.svg"
NS = 'xmlns:media="http://search.yahoo.com/mrss/"'
POLYGON = [
    ("Nine resolutions you might keep in 2027", "p1", "<p>Stop buying new games and keep a bedtime. "
     "Nine small promises that survive January, from a backlog amnesty to one night a week with no screens.</p>"),
    ("The five best fantasy films of 2001, ranked", "p2", "<p>The five best fantasy films of 2001, ranked: "
     "from <b>The Lord of the Rings</b> to Spirited Away &amp; a surprise or two that held up better than you remember.</p>"),
    ("A very long title that keeps going to show how the row wraps over two lines at 390 wide", "p3",
     "<![CDATA[<div>An <i>animal</i> crossing guide for the long winter, with the villagers worth keeping.</div>]]>"),
]
RPS = [
    ("The best strategy games to play this winter", "r1", "Slow games for short days: a tour of the genre's best from the last year."),
    ("Hades 3 has been announced", None, "No picture on this one, so it stays an ordinary row."),
    ("Why the cosy farming game keeps winning", "r2", "A look at what made the genre last, and the next ones to wait for."),
]
SELFHOSTED = [
    ("My home stack in 2026", "s1", "A tour of what runs at home."),
    ("Immich 2.4 is out", "s2", "Faster search and shared albums."),
]


def when(hours: int) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours, minutes=12)


def rss(title: str, items: list[tuple[str, str | None, str]], tag: str) -> bytes:
    out = []
    for n, (name, pic, text) in enumerate(items):
        cdata = text if text.startswith("<![CDATA[") else escape(text)
        image = f'<media:{tag} url="{PIC.format(pic)}" medium="image"/>' if pic else ""
        out.append(f"<item><title>{escape(name)}</title><link>https://example.org/{title[:2].lower()}/{n}</link>"
                   f"<pubDate>{format_datetime(when(n + 1))}</pubDate><description>{cdata}</description>{image}</item>")
    return f'<rss version="2.0" {NS}><channel><title>{title}</title>{"".join(out)}</channel></rss>'.encode()


def atom(title: str, items: list[tuple[str, str | None, str]]) -> bytes:
    out = []
    for n, (name, pic, text) in enumerate(items):
        enclosure = f'<link rel="enclosure" type="image/svg+xml" href="{PIC.format(pic)}"/>' if pic else ""
        out.append(f'<entry><title>{escape(name)}</title><link rel="alternate" href="https://example.org/rps/{n}"/>'
                   f"{enclosure}<updated>{when(n + 2).strftime('%Y-%m-%dT%H:%M:%SZ')}</updated>"
                   f"<summary>{escape(text)}</summary></entry>")
    return f'<feed xmlns="http://www.w3.org/2005/Atom"><title>{title}</title>{"".join(out)}</feed>'.encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = {
            "/polygon.xml": lambda: rss("Polygon", POLYGON, "content"),
            "/rps.xml": lambda: atom("Rock Paper Shotgun", RPS),
            "/selfhosted.xml": lambda: rss("Selfhosted blog", SELFHOSTED, "thumbnail"),
        }.get(self.path)
        if body is None:
            self.send_error(404)
            return
        data = body()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
