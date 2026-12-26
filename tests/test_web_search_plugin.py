"""HRN.12: plugins/web-search gives the assistant ``web_search__search`` and ``web_search__fetch``.

The repo's real plugin, database, runtime and stdio MCP ``handle``. Only the outbound network is
faked: ``urllib.request.urlopen`` for the search service, and for page reads the resolver
(``socket.getaddrinfo``) plus ``socket.create_connection``, which hands the plugin's pinned
connection to a local HTTP server standing in for the public site.
"""

import email.message
import io
import json
import socket
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from glueos.domain import cmd
from glueos.mcp_tools import list_tools, stdio
from glueos.plugins import registry

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
ID = "web-search"
SEARCH, FETCH = "web_search__search", "web_search__fetch"
PUBLIC_IP = "93.184.215.14"
BRAVE_KEY = "brave-secret-key-123"
PAGE = (
    "<html><head><title>Weather in Madrid</title><style>p{color:red}</style>"
    "<script>var secret = 1;</script></head><body><nav>Menu</nav>"
    "<h1>Tomorrow</h1><p>Sunny, <b>24&deg;C</b>.</p><ul><li>Wind: light</li></ul></body></html>"
)

Route = Callable[[BaseHTTPRequestHandler], None]


def reply(status: int, body: bytes = b"", **headers: str) -> Route:
    def send(h: BaseHTTPRequestHandler) -> None:
        h.send_response(status)
        for k, v in {"Content-Length": str(len(body)), **headers}.items():
            h.send_header(k.replace("_", "-"), v)
        h.end_headers()
        h.wfile.write(body)

    return send


class Net:
    """The faked network: DNS answers by host; every connection reaches ``routes`` by path."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dns: dict[str, list[str]] = {"example.com": [PUBLIC_IP]}
        self.lookups: list[str] = []
        self.connects: list[tuple[str, int]] = []
        self.hosts: list[str] = []
        self.routes: dict[str, Route] = {}
        self.search: Any = {"results": []}
        self.searches: list[urllib.request.Request] = []
        net = self

        class Site(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the stdlib's name
                net.hosts.append(self.headers["Host"])
                net.routes.get(self.path, reply(404))(self)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib's name
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        monkeypatch.setattr(socket, "getaddrinfo", self._resolve)
        monkeypatch.setattr(socket, "create_connection", self._connect)
        monkeypatch.setattr(urllib.request, "urlopen", self._urlopen)

    def _connect(self, address: tuple[str, int], timeout: float | None = None) -> socket.socket:
        self.connects.append(address)
        sock = socket.socket()
        sock.settimeout(timeout)
        sock.connect(self.server.server_address[:2])  # a literal IP: no resolver involved
        return sock

    def _resolve(self, host: str, port: int, *args: Any, **kw: Any) -> list[Any]:
        self.lookups.append(host)
        if host not in self.dns:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in self.dns[host]]

    def _urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> Any:
        self.searches.append(request)
        if isinstance(self.search, BaseException):
            raise self.search
        return io.BytesIO(json.dumps(self.search).encode())


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> Iterator[Net]:
    fake = Net(monkeypatch)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def plugin(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> Callable[..., object]:
    monkeypatch.setenv("GLUEOS_PLUGINS_DIR", str(PLUGINS))
    (manifest,) = [m for m in registry.discover(PLUGINS) if m["id"] == ID]
    registry.install(conn, manifest)
    return lambda **config: registry.enable(conn, ID, config)


def call(conn: sqlite3.Connection, name: str, **args: Any) -> tuple[bool, Any]:
    enabled = {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    msg = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    reply_ = stdio.handle(conn, cmd.SCOPE, enabled, msg)
    assert reply_ is not None
    text = reply_["result"]["content"][0]["text"]
    return reply_["result"]["isError"], (text if reply_["result"]["isError"] else json.loads(text))


def last_error(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT last_error FROM source_health WHERE plugin_id = ?", (ID,)).fetchone()
    return row[0]


# --- listing and search ---------------------------------------------------------------------------


def test_installed_disabled_then_listed_once_enabled(
    conn: sqlite3.Connection, plugin: Callable[..., None]
) -> None:
    assert not {SEARCH, FETCH} & {t["name"] for t in list_tools(cmd.SCOPE, conn)}
    plugin()
    assert {SEARCH, FETCH} <= {t["name"] for t in list_tools(cmd.SCOPE, conn)}


def test_search_without_a_service_says_how_to_set_it_up(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin()
    failed, out = call(conn, SEARCH, query="madrid weather")
    assert failed and "add a SearXNG address or a Brave Search key" in out
    assert net.searches == []


def test_search_with_searxng_returns_checked_plain_results(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin(searxng_url="http://searxng.lan:8888/base/")
    net.search = {"results": [
        {"title": "<b>Madrid</b> &amp; weather", "url": "https://example.com/w",
         "content": " Sun\n"},
        {"title": "no url"},
        {"title": "bad scheme", "url": "javascript:alert(1)"},
        "junk",
        {"title": "second", "url": "http://example.org/", "content": 42},
    ]}  # fmt: skip
    failed, out = call(conn, SEARCH, query="madrid weather", max_results=5)
    assert not failed, out
    assert out == [
        {"title": "Madrid & weather", "url": "https://example.com/w", "snippet": "Sun"},
        {"title": "second", "url": "http://example.org/", "snippet": ""},
    ]
    url = urlsplit(net.searches[0].full_url)
    assert (url.netloc, url.path) == ("searxng.lan:8888", "/base/search")
    assert parse_qs(url.query) == {"q": ["madrid weather"], "format": ["json"]}


def test_search_with_brave_keeps_the_key_out_of_answers(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin(brave_key=BRAVE_KEY)
    net.search = {
        "web": {"results": [{"title": "A", "url": "https://a.example/", "description": "d"}]}
    }
    assert call(conn, SEARCH, query="q", max_results=1) == (
        False, [{"title": "A", "url": "https://a.example/", "snippet": "d"}]
    )  # fmt: skip
    (request,) = net.searches
    assert request.unredirected_hdrs["X-subscription-token"] == BRAVE_KEY  # not on redirects
    assert parse_qs(urlsplit(request.full_url).query)["count"] == ["1"]
    net.search = urllib.error.HTTPError(request.full_url, 401, "no", email.message.Message(), None)
    failed, out = call(conn, SEARCH, query="q")
    assert (failed, BRAVE_KEY in out) == (True, False)
    assert "answered 401" in out and BRAVE_KEY not in (last_error(conn) or "")


def test_a_bad_query_never_reaches_the_service(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin(brave_key=BRAVE_KEY)
    assert call(conn, SEARCH, query="")[0]
    assert call(conn, SEARCH, query="q", max_results=50)[0]
    assert net.searches == []


# --- fetch ----------------------------------------------------------------------------------------


def test_fetch_reads_a_public_page_as_text_over_the_pinned_address(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin()
    net.routes["/w?city=madrid"] = reply(
        200, PAGE.encode(), Content_Type="text/html; charset=utf-8"
    )
    failed, out = call(conn, FETCH, url="http://example.com/w?city=madrid#today")
    assert not failed, out
    assert out == {
        "url": "http://example.com/w?city=madrid",
        "title": "Weather in Madrid",
        "text": "Menu\n\nTomorrow\n\nSunny, 24°C.\n\n- Wind: light",
        "truncated": False,
    }
    assert net.connects == [(PUBLIC_IP, 80)]  # the checked address, never the name again
    assert net.lookups == ["example.com"] and net.hosts == ["example.com"]
    assert last_error(conn) is None


def test_fetch_cuts_long_text_and_refuses_what_is_not_text(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin()
    net.routes["/long"] = reply(200, b"x" * 5000, Content_Type="text/plain")
    net.routes["/file.pdf"] = reply(200, b"%PDF", Content_Type="application/pdf")
    net.routes["/gone"] = reply(404)
    failed, out = call(conn, FETCH, url="http://example.com/long", max_chars=500)
    assert (failed, len(out["text"]), out["truncated"]) == (False, 500, True)
    failed, out = call(conn, FETCH, url="http://example.com/file.pdf")
    assert failed and "not text (application/pdf)" in out
    failed, out = call(conn, FETCH, url="http://example.com/gone")
    assert failed and "answered 404" in out


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8000/api",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fe80::1]/",
        "http://100.64.0.1/",
        "http://metadata.google.internal/",
        "http://intranet.example/",  # resolves to a private address
        "http://mixed.example/",  # one public and one private answer
    ],
)
def test_fetch_refuses_this_servers_own_network(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net, url: str
) -> None:
    plugin()
    net.dns |= {"intranet.example": ["10.1.2.3"], "mixed.example": [PUBLIC_IP, "172.17.0.1"]}
    failed, out = call(conn, FETCH, url=url)
    assert failed and "own network" in out
    assert net.connects == []


@pytest.mark.parametrize(
    ("url", "said"),
    [
        ("file:///etc/passwd", "only http and https"),
        ("ftp://example.com/", "only http and https"),
        ("http://user:pw@example.com/", "user name or password"),
        ("http://nowhere.example/", "could not be found"),
    ],
)
def test_fetch_refuses_other_addresses(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net, url: str, said: str
) -> None:
    plugin()
    failed, out = call(conn, FETCH, url=url)
    assert failed and said in out
    assert net.connects == []


def test_every_redirect_is_checked_again(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin()
    net.dns["intranet.example"] = ["10.1.2.3"]
    net.routes["/hop"] = reply(302, Location="/page")
    net.routes["/page"] = reply(200, b"<p>made it</p>", Content_Type="text/html")
    net.routes["/sneaky"] = reply(301, Location="http://intranet.example/admin")
    net.routes["/to-loopback"] = reply(307, Location="http://127.0.0.1:8000/")
    net.routes["/loop"] = reply(302, Location="/loop")
    failed, out = call(conn, FETCH, url="http://example.com/hop")
    assert (failed, out["url"], out["text"]) == (False, "http://example.com/page", "made it")
    for start in ("/sneaky", "/to-loopback"):
        net.connects.clear()
        failed, out = call(conn, FETCH, url=f"http://example.com{start}")
        assert failed and "own network" in out
        assert net.connects == [(PUBLIC_IP, 80)]  # the first hop only
    failed, out = call(conn, FETCH, url="http://example.com/loop")
    assert failed and "redirected more than 5 times" in out


def test_https_is_pinned_too_and_a_failure_degrades_the_plugin(
    conn: sqlite3.Connection, plugin: Callable[..., None], net: Net
) -> None:
    plugin()
    failed, out = call(conn, FETCH, url="https://example.com/secure")  # the fake site has no TLS
    assert failed and "could not be reached" in out
    assert net.connects == [(PUBLIC_IP, 443)]
    assert last_error(conn) is not None
