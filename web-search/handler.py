"""Two assistant tools: search the web, and read one public page as text. No model calls.

``search`` asks the search service in the config: a SearXNG instance's JSON API (``searxng_url``)
or else the Brave Search API (``brave_key``, ``writeOnly``). It is the user's own choice, so it may
live on their network; the address guard below is for the URLs a model picks.

``fetch`` reads one public page. The server can reach loopback, Docker networks and the LAN, so
every hop is checked before it is requested: http or https only, no credentials in the URL, and
*every* address the name resolves to must be public (no loopback, private, ULA, link-local, CGNAT,
multicast, reserved, unspecified or cloud-metadata address, also when wrapped in IPv6). Redirects
are followed by hand, at most ``MAX_REDIRECTS``, each one checked again. The connection goes to the
checked address itself, with the name only in the ``Host`` header and as the TLS name, so a second
DNS answer (rebinding) is never asked for, and no proxy sits between the check and the socket.
The whole fetch has ``TIMEOUT_SECONDS`` and reads at most ``MAX_BYTES``; HTML becomes readable text
with the standard parser, other text passes through, anything else is refused.

Every answer is untrusted: only checked fields of the expected types leave this file, and errors
are plain words for the model that never quote the key or the search service's address. A failure
raises, so the runtime records it in ``source_health`` and the model gets a tool error.
"""

import codecs
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
USER_AGENT = "Mozilla/5.0 (compatible; GlueOS web reader)"  # generic: nothing about the person
TIMEOUT_SECONDS = 10  # one search, or one whole fetch with its redirects
MAX_BYTES = 2_000_000  # body read per fetch; the rest is cut (truncated)
MAX_SEARCH_BODY = 1_000_000
MAX_REDIRECTS = 5
SNIPPET_MAX = 500
METADATA_HOSTS = {"metadata.google.internal", "metadata", "instance-data"}
HTML_TYPES = ("text/html", "application/xhtml+xml")
TEXT_TYPES = (
    "application/json",
    "application/ld+json",
    "application/xml",
    "application/rss+xml",
    "application/atom+xml",
)


class WebError(Exception):
    """A search or fetch that cannot be done; the message is for the model, in plain words."""


def handle(ctx, trigger, payload):
    if trigger["name"] == "search":
        return search(ctx.config, payload["query"], payload.get("max_results", 5))
    if trigger["name"] == "fetch":
        return fetch(payload["url"], payload.get("max_chars", 20_000))
    raise WebError(f"no tool named {trigger['name']}")


# --- search -------------------------------------------------------------------------------------


def _plain(text):
    """A snippet as plain text: tags dropped, entities decoded, whitespace collapsed."""
    text = html.unescape(re.sub(r"<[^>]*>", "", text if isinstance(text, str) else ""))
    return " ".join(text.split())[:SNIPPET_MAX]


def search(config, query, max_results):
    """``[{title, url, snippet}]`` for ``query``. Raises ``WebError``."""
    searxng = config.get("searxng_url")
    key = config.get("brave_key")
    if isinstance(searxng, str) and searxng.strip():
        base = searxng.strip().rstrip("/") + "/search?"
        params = urllib.parse.urlencode({"q": query, "format": "json"})
        request = urllib.request.Request(base + params)
        field, which = "content", "searxng"
    elif isinstance(key, str) and key.strip():
        params = urllib.parse.urlencode({"q": query, "count": max_results})
        request = urllib.request.Request(f"{BRAVE_URL}?{params}")
        request.add_unredirected_header("X-Subscription-Token", key.strip())  # not on redirects
        field, which = "description", "brave"
    else:
        raise WebError(
            "web search is not set up: add a SearXNG address or a Brave Search key to the Web"
            " search plugin in Settings. You can still read a page with web_search__fetch."
        )
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read(MAX_SEARCH_BODY + 1)
    except urllib.error.HTTPError as err:
        hint = " (is the json format turned on in SearXNG?)" if which == "searxng" else ""
        raise WebError(f"the search service answered {err.code}{hint}") from None
    except (OSError, ValueError):  # URLError and timeouts are OSErrors
        raise WebError("the search service could not be reached or did not answer") from None
    if len(body) > MAX_SEARCH_BODY:
        raise WebError("the search service sent an answer too large to read")
    try:
        data = json.loads(body)
    except ValueError:
        raise WebError("the search service sent an answer that is not JSON") from None
    if which == "brave":
        data = data.get("web") if isinstance(data, dict) else None
    found = data.get("results") if isinstance(data, dict) else None
    results = [
        {"title": _plain(r.get("title")), "url": url, "snippet": _plain(r.get(field))}
        for r in (found if isinstance(found, list) else [])
        if isinstance(r, dict)
        and isinstance(url := r.get("url"), str)
        and len(url) <= 2000
        and url.startswith(("http://", "https://"))
    ]
    return results[:max_results]


# --- fetch: the address guard -------------------------------------------------------------------


def resolve(host, port):
    """Every address ``host`` resolves to, in the resolver's order."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def public(address):
    """Whether ``address`` is a public unicast address a fetch may connect to."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in ipaddress.ip_network("64:ff9b::/96"):  # NAT64
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None and not public(str(embedded)):
            return False
    return ip.is_global and not ip.is_multicast  # is_global excludes CGNAT, link-local, metadata


def checked(url):
    """``(parts, host, port, address)`` for a URL that may be read; ``WebError`` otherwise."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise WebError("that is not a page address") from None
    if parts.scheme not in ("http", "https"):
        raise WebError("only http and https pages can be read")
    if parts.username is not None or parts.password is not None:
        raise WebError("a page address with a user name or password is not read")
    try:
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise WebError("that is not a page address") from None
    if not host:
        raise WebError("the page address has no host")
    if host in METADATA_HOSTS or host == "localhost" or host.endswith((".localhost", ".internal")):
        raise WebError("that address is on this server's own network and is not read")
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            addresses = resolve(host, port)
        except (OSError, UnicodeError):
            raise WebError("that site's name could not be found") from None
    if not addresses:
        raise WebError("that site's name could not be found")
    if not all(public(a) for a in addresses):  # one private answer is enough to refuse
        raise WebError("that address is on this server's own network and is not read")
    return parts, host, port, addresses[0]


class _Pinned(http.client.HTTPConnection):
    """Talks to ``host`` (Host header) at the checked ``address``, never resolving it again."""

    def __init__(self, host, port, address, timeout):
        super().__init__(host, port, timeout=timeout)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


class _PinnedTLS(http.client.HTTPSConnection):
    """As ``_Pinned``, over TLS: the certificate must be valid for ``host`` (also the SNI)."""

    def __init__(self, host, port, address, timeout):
        self.tls = ssl.create_default_context()  # verifies the certificate and its name
        super().__init__(host, port, timeout=timeout, context=self.tls)
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self.tls.wrap_socket(sock, server_hostname=self.host)


# --- fetch: HTML to text ------------------------------------------------------------------------

SKIP = {"script", "style", "noscript", "template", "svg", "head", "iframe", "object", "canvas"}
BLOCK = {
    "p", "div", "br", "hr", "li", "ul", "ol", "tr", "table", "section", "article", "header",
    "footer", "nav", "aside", "main", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote",
    "dd", "dt", "dl", "figcaption", "form", "td", "th",
}  # fmt: skip
VOID = {"br", "hr", "img", "meta", "link", "input", "area", "base", "col", "source", "wbr"}


class _Reader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.title, self.skipping, self.in_title = [], [], [], False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        elif tag in SKIP and tag not in VOID:
            self.skipping.append(tag)
        elif tag in BLOCK:
            self.parts.append("\n")
        if tag == "li" and not self.skipping:
            self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        elif tag in SKIP and tag in self.skipping:
            while self.skipping and self.skipping.pop() != tag:
                pass
        elif tag in BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        elif not self.skipping:
            self.parts.append(data)


def _tidy(text):
    lines = (" ".join(line.split()) for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_text(markup):
    """``(title, readable text)`` of an HTML page: scripts, styles and markup dropped."""
    reader = _Reader()
    reader.feed(markup)
    reader.close()
    title = " ".join("".join(reader.title).split()) or None
    return title, _tidy("".join(reader.parts))


def _charset(content_type, head):
    found = re.search(r"charset=[\"']?([\w.:-]+)", content_type, re.I) or re.search(
        rb"<meta[^>]+charset=[\"']?([\w.:-]+)", head[:4096], re.I
    )
    if found:
        name = found.group(1)
        name = name.decode("ascii", "replace") if isinstance(name, bytes) else name
        try:
            return codecs.lookup(name).name
        except LookupError:
            pass
    return "utf-8"


# --- fetch --------------------------------------------------------------------------------------


def fetch(url, max_chars):
    """``{url (final), title, text, truncated}`` of one public page. Raises ``WebError``."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            parts, host, port, address = checked(current)
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            kind = _PinnedTLS if parts.scheme == "https" else _Pinned
            conn = kind(host, port, address, left)
            try:
                target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
                conn.request("GET", target, headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
                    "Accept-Encoding": "identity",
                })  # fmt: skip
                response = conn.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("location")
                    if not location:
                        raise WebError("the page redirected without saying where")
                    current = urllib.parse.urljoin(current, location.strip())
                    continue
                return _read(response, urllib.parse.urldefrag(current)[0], max_chars, deadline)
            finally:
                conn.close()
        raise WebError(f"the page redirected more than {MAX_REDIRECTS} times")
    except TimeoutError:  # socket.timeout too
        raise WebError(f"the page did not load within {TIMEOUT_SECONDS} seconds") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise WebError("the page could not be reached") from None


def _read(response, url, max_chars, deadline):
    if response.status >= 400:
        raise WebError(f"the page answered {response.status}")
    content_type = (response.getheader("content-type") or "").lower()
    kind = content_type.split(";", 1)[0].strip()
    if kind and kind not in HTML_TYPES and kind not in TEXT_TYPES and not kind.startswith("text/"):
        raise WebError(f"that page is not text ({kind[:80]}); only web pages and text are read")
    body, cut = bytearray(), False
    while chunk := response.read(64 * 1024):
        if time.monotonic() > deadline:
            raise TimeoutError
        body += chunk
        if len(body) >= MAX_BYTES:
            del body[MAX_BYTES:]
            cut = True
            break
    raw = bytes(body)
    decoded = raw.decode(_charset(content_type, raw), errors="replace")
    is_html = kind in HTML_TYPES or (not kind and decoded.lstrip()[:1] == "<")
    title, text = html_text(decoded) if is_html else (None, decoded.strip())
    return {
        "url": url,
        "title": title,
        "text": text[:max_chars],
        "truncated": cut or len(text) > max_chars,
    }
