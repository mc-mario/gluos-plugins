"""GitHub releases: the repositories you follow on Home, and a question in Now for a linked one.

No model anywhere. The followed repositories are the ``repositories`` setting, nothing else: Follow
adds one to it and Stop takes it out, as the Settings page does.

**The block** (``plugin:github-releases:releases``, Home's list column). About once an hour
(``cron``) each followed repository's ``releases/latest`` is read from GitHub, with the ``ETag`` of
the last read in ``If-None-Match``: a ``304`` costs none of the 60 reads an hour GitHub allows
without a token. The reads of one hour are counted in the ``budget`` record, never past
:data:`HOURLY` without a token, the repositories read longest ago first; a repository left out
says so on its row. One ``List``, newest release first, a row per repository: ``owner/name ·
version``, one caption (the age, then the first line of the release notes cleaned to plain words,
:func:`plain`; a ``List`` row holds text, never a ``Time``) and a link to the release. A repository
GitHub could not answer for is marked failed on its own row (with what it last read, when it has),
one with no release says *No releases yet*.

**The question** (``on_ingest`` and ``on_object_saved`` of a note). The note's text is read
(``objects:read``) and each ``github.com/owner/name`` address in it that is neither followed nor
asked about before is looked up and, when GitHub has a release of it, asked once in Now with
``ctx.ask_human`` (*Follow releases of owner/name?*, the latest version and its age under it,
*Follow releases* or *No*, left for seven days). What was asked is an ``asked`` record by node id:
``on_answered`` finds it there. A repository with no release, or that GitHub did not answer for, is
not asked about (nothing to follow yet, or nothing known), and is looked at again on the note's next
save. Asked once means once whatever came of it: answered either way, left to expire or dismissed.

**The settings page's check** (``{"type": "check"}``). With a token, one ``GET /user`` says whose
it is, or that GitHub refused it; without one nothing is asked and the page says the public limit.
The repositories are not asked about: that would cost a read each.

**The head of the note** (slot ``object.head``). Follow heads the note it was asked about with
``owner/name``, *Following*, its latest version with a ``Time``, and a Stop button
(action ``stop``, ``command`` false). Stop, here or by removing the repository from the setting
(taken in at the next hour's run), takes the head away. A note that already holds another plugin's
head is left alone. The note's own text is never written, and no line is left in its
*What was done* (a plugin has no way to write one outside a capture's run).
"""

import contextlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

ID = "github-releases"
API = "https://api.github.com"
BLOCK = f"plugin:{ID}:releases"
TIMEOUT_SECONDS = 10
MAX_BYTES = 1_000_000
MAX_REPOS = 30
HOURLY = 55  # of the 60 reads an hour GitHub allows without a token; the rest is for questions
WITH_TOKEN = 500
MAX_ASKS = 3  # questions one note may raise in one run
STAY_HOURS = 3  # a card nobody refreshes leaves Home after this
ASK_DAYS = 7
SHOW_FIRST = 6
LINE_MAX = 60
FOLLOW, NO = "follow", "no"
NO_TOKEN_NOTE = "GitHub's limit of 60 reads an hour is used up; it is read again next hour"

REPO = re.compile(
    r"^\s*(?:(?:https?://)?(?:www\.)?github\.com/)?([A-Za-z0-9][A-Za-z0-9-]{0,38})"
    r"/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?\s*$"
)
LINK = re.compile(
    r"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})"
    r"/([A-Za-z0-9._-]{1,100})",
    re.IGNORECASE,
)
NOT_OWNERS = {
    "about", "apps", "collections", "contact", "customer-stories", "enterprise", "events",
    "explore", "features", "issues", "login", "marketplace", "new", "notifications", "orgs",
    "pricing", "pulls", "search", "security", "settings", "sponsors", "team", "topics",
    "trending", "users", "join", "site", "readme", "organizations", "codespaces", "gist",
}  # fmt: skip
GENERIC = {
    "what's changed", "whats changed", "changelog", "release notes", "highlights", "summary",
    "overview", "what's new", "bug fixes", "fixes", "features", "new features", "changes",
    "improvements", "full changelog", "new contributors", "notes", "release", "breaking changes",
}  # fmt: skip
MONTHS = {m: n for n, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}  # noqa: SIM905


class ReleasesError(Exception):
    """Something the owner can act on; the words are theirs, never with an address or a key."""

    for_owner = True


def handle(ctx, trigger, payload):
    kind = trigger["type"]
    if kind == "check":  # settings typed or saved, under check: read only, nothing saved
        return check(ctx)
    if kind == "cron" or (kind == "action" and trigger["id"] == "refresh"):
        return refresh(ctx)
    if kind == "action":
        return stop(ctx, payload)
    if kind == "on_answered":
        return answered(ctx, payload)
    return noticed(ctx, payload.get("object_id"))


# --- the repositories ---


def repo_of(text):
    """``owner/name`` as written, from the setting or a pasted address; None when it is neither."""
    found = REPO.match(text) if isinstance(text, str) else None
    if found is None or found.group(1).lower() in NOT_OWNERS or found.group(2) in (".", ".."):
        return None
    return f"{found.group(1)}/{found.group(2)}"


def key_of(repo):
    return repo.lower()


def followed(ctx):
    """The setting's repositories in its order, as ``owner/name``, once each, and the entries
    that are none (shown on the block as rows that say so)."""
    repos, wrong, seen = [], [], set()
    for text in ctx.config.get("repositories") or []:
        repo = repo_of(text)
        if repo is None:
            if isinstance(text, str) and text.strip():
                wrong.append(text.strip()[:60])
        elif key_of(repo) not in seen:
            seen.add(key_of(repo))
            repos.append(repo)
    return repos, wrong


def links_in(note):
    """Each repository a note's words link to, once, in the order they come."""
    texts = [note.get("title") or ""]

    def walk(value):
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for name, item in value.items():
                if name not in ("id", "type"):
                    walk(item)

    walk(note.get("blocks"))
    found, seen = [], set()
    for text in texts:
        for owner, name in LINK.findall(text):
            repo = repo_of(f"{owner}/{name.rstrip('.')}")
            if repo is not None and key_of(repo) not in seen:
                seen.add(key_of(repo))
                found.append(repo)
    return found


def all_of(ctx, collection):
    rows, after = [], None
    while True:
        page = ctx.query_page(collection, after=after, limit=200)
        rows += page["records"]
        if not page["has_more"]:
            return rows
        after = page["next_after"]


def release_id(repo):
    return f"{ID}:release:{key_of(repo)}"


# --- reading GitHub ---


def fetch(base, repo, etag, token):
    """``(status, body, etag, remaining)`` of one ``releases/latest``; a status of 0 when GitHub
    did not answer at all. No ctx here: reads run side by side."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"GlueOS-{ID}/0.1.0",
    }
    if etag:
        headers["If-None-Match"] = etag
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{base}/repos/{repo}/releases/latest", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_BYTES + 1)
            head = getattr(response, "headers", None) or {}
            body = json.loads(raw) if len(raw) <= MAX_BYTES else None
            return 200, body, head.get("ETag"), head.get("X-RateLimit-Remaining")
    except urllib.error.HTTPError as err:
        head = err.headers or {}
        return err.code, None, None, head.get("X-RateLimit-Remaining")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, None, None, None


def base_of(ctx):
    return (ctx.config.get("api_address") or API).rstrip("/")


# --- the settings page's check ---

CHECK_TIMEOUT = 6  # one call, well under the 15 s the server gives a check
CHECK_PART = {"id": "github", "title": "GitHub"}  # the id of the page's group
NO_TOKEN_SAYS = "No token: it reads public repositories, 60 reads an hour"
TOKEN_REFUSED = (
    "GitHub does not take this token. Make a new one at https://github.com/settings/tokens: one"
    " with no permissions reads public repositories."
)
NOTHING_THERE = (
    "Nothing answers at this address as GitHub's API. Leave https://api.github.com unless yours is"
    " a GitHub Enterprise Server."
)


def check(ctx):
    """The settings page's check: one part, the page's GitHub group. With a token, one ``GET
    /user`` with a short timeout says whose it is; without one nothing is asked. The repositories
    are not asked about: that would be a read each. Its words never carry the token."""
    token = str(ctx.config.get("token") or "").strip()
    if not token:
        return _checked(True, NO_TOKEN_SAYS)
    base = base_of(ctx)
    request = urllib.request.Request(f"{base}/user", headers={
        "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"GlueOS-{ID}/0.2.0", "Authorization": f"Bearer {token}",
    })  # fmt: skip
    own_address = base != API
    try:
        with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT) as response:
            answer = json.loads(response.read(MAX_BYTES))
    except urllib.error.HTTPError as err:
        left = (err.headers or {}).get("X-RateLimit-Remaining")
        if err.code == 401:
            return _checked(False, "It does not take the token", ("token", TOKEN_REFUSED))
        if err.code == 404 and own_address:
            return _checked(False, "No GitHub API there", ("api_address", NOTHING_THERE))
        if err.code in (403, 429) and str(left) == "0":
            return _checked(False, "GitHub's hourly limit is used up: try again later")
        return _checked(False, "GitHub answers with an error: try again in a while")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        if own_address:
            return _checked(False, "Nothing answers", ("api_address", NOTHING_THERE))
        return _checked(False, "GitHub does not answer: try again in a while")
    login = answer.get("login") if isinstance(answer, dict) else None
    if isinstance(login, str) and login.strip():
        return _checked(True, f"Connected as {' '.join(login.split())[:80]}")
    if own_address:
        return _checked(False, "No GitHub API there", ("api_address", NOTHING_THERE))
    return _checked(True, "Connected")


def _checked(ok, says, problem=None):
    problems = [{"key": problem[0], "message": problem[1]}] if problem else []
    return {"parts": [{**CHECK_PART, "ok": ok, "says": says}], "problems": problems}


def hour_of(at):
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H")


def room(ctx, token):
    """How many reads this hour still has, and the record that counts them."""
    spent = ctx.query_records("budget", limit=1)
    used = spent[0].data["used"] if spent and spent[0].data["hour"] == hour_of(ctx.at) else 0
    return max((WITH_TOKEN if token else HOURLY) - used, 0), used


def read(ctx, repos):
    """Read these repositories' latest releases (oldest read first, as many as the hour has room
    for) and keep what came: ``{key: data}`` of the ``release`` record of each, new or kept."""
    token = ctx.config.get("token") or ""
    held = {r.data["repo"].lower(): r for r in all_of(ctx, "release")}
    left, used = room(ctx, token)
    order = sorted(
        repos, key=lambda r: held[key_of(r)].data["checked_at"] if key_of(r) in held else ""
    )
    todo, skipped = order[:left], order[left:]
    base = base_of(ctx)
    with ThreadPoolExecutor(max_workers=6) as pool:
        got = list(
            pool.map(
                lambda r: fetch(
                    base, r, held[key_of(r)].data.get("etag") if key_of(r) in held else None, token
                ),
                todo,
            )
        )
    out, spent = {}, 0
    for repo, (status, body, etag, remaining) in zip(todo, got, strict=True):
        before = held[key_of(repo)].data if key_of(repo) in held else None
        spent += status not in (0, 304)
        out[key_of(repo)] = keep(
            ctx, repo, before, status, body, etag, limited_by(status, remaining)
        )
    for repo in skipped:
        before = held[key_of(repo)].data if key_of(repo) in held else None
        out[key_of(repo)] = keep(ctx, repo, before, 429, None, None, NO_TOKEN_NOTE)
    if spent:
        ctx.put_record(
            "budget", {"hour": hour_of(ctx.at), "used": used + spent}, record_id=f"{ID}:budget"
        )
    return out


def limited_by(status, remaining):
    if status == 429 or (status == 403 and remaining == "0"):
        return "GitHub's hourly limit is used up"
    return None


def keep(ctx, repo, before, status, body, etag, limit):
    """The ``release`` record after one read: a 304 and a 404 are answers, anything else is a
    failure that keeps what was read before."""
    data = {**(before or {}), "repo": repo, "checked_at": stamp(ctx.at), "error": None}
    data.setdefault("has_release", False)
    if status == 304 and before is not None:
        pass
    elif status == 200 and isinstance(body, dict) and isinstance(body.get("tag_name"), str):
        data.update(release_of(repo, body, etag))
    elif status == 404:  # no release (or no such repository: GitHub says the same)
        data = {"repo": repo, "checked_at": data["checked_at"], "has_release": False, "error": None}
    elif limit:
        data["error"] = limit
    elif status == 401:
        data["error"] = "GitHub did not accept the token"
    elif status == 403:
        data["error"] = "GitHub refused the read"
    else:
        data["error"] = "GitHub did not answer"
    ctx.put_record("release", data, record_id=release_id(repo))
    return data


def release_of(repo, body, etag):
    published = body.get("published_at") or body.get("created_at")
    tag = body["tag_name"][:200]
    page = body.get("html_url")
    shown = {
        "has_release": True,
        "tag": tag,
        "line": plain(body.get("body"), tag, body.get("name"), published),
        "url": page
        if isinstance(page, str) and re.match(r"^https?://\S+$", page) and len(page) <= 2048
        else f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(tag)}",
    }  # fmt: skip
    if isinstance(published, str) and moment(published) is not None:
        shown["published_at"] = published
    if etag:
        shown["etag"] = etag[:200]
    return shown


# --- the words of a release ---


def plain(body, tag, name, published):
    """The first line of the notes that says something, in plain words: no Markdown, no heading,
    no link's address, no date it repeats; the release's name when the notes say nothing."""
    day = moment(published)
    own = {version_of(tag).lower(), str(name or "").strip().lower(), tag.lower()}
    text = re.sub(r"<!--.*?-->", " ", body if isinstance(body, str) else "", flags=re.DOTALL)
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    for line in text.splitlines():
        said = tidy(line, day)
        if said and said.lower() not in own | GENERIC and not versionlike(said):
            return cut(said)
    named = tidy(str(name or ""), day)
    if (
        named
        and named.lower() not in {version_of(tag).lower(), tag.lower()}
        and not versionlike(named)
    ):
        return cut(named)
    return ""


def versionlike(text):
    return (
        re.fullmatch(r"(?:v|version |release )?\d+(?:\.\d+)*[\w.+-]*", text, re.IGNORECASE)
        is not None
    )


def tidy(line, day):
    line = re.sub(r"^\s*(?:[-*_]{3,}|={3,})\s*$", "", line)
    line = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", line)  # a picture says nothing in words
    line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)  # a link keeps its text
    line = re.sub(r"\[([^\]]*)\]\[[^\]]*\]", r"\1", line)
    line = re.sub(r"<[^>]+>", " ", line)
    line = re.sub(r"https?://\S+", " ", line)
    line = re.sub(r"^\s{0,3}(?:#{1,6}|>)\s*", "", line)
    line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?", "", line)
    line = re.sub(r"(\*\*|__|~~|`)", "", line)
    line = re.sub(r"(?<![\w*])[*_]+|[*_]+(?![\w*])", "", line)
    line = re.sub(r"\s+by\s+@[\w-]+(?:\s+in)?\s*$", "", line)  # GitHub's own "by @user in <pull>"
    line = dates_out(line, day)
    line = re.sub(r"[(\[]\s*[)\]]", " ", line)
    line = re.sub(r"\s+", " ", line).strip()
    return re.sub(r"^[\s\-–—:·,|.]+|[\s\-–—:·,|]+$", "", line)


def dates_out(line, day):
    """Take out each date that is the release's own day (a day either side, for the zone)."""
    if day is None:
        return line

    def keeps(found):
        stated = date_of(found)
        return stated is not None and abs((stated - day.date()).days) <= 1

    said = DATES.sub(lambda found: " " if keeps(found) else found.group(0), line)
    if said != line:  # the words that only introduced the date go with it
        words = r"(?:released|published|release date|dated|date|on)"
        said = re.sub(rf"(?i)(?:\b{words}\b\s*[:\-–—]?\s*)+$", " ", said)
        said = re.sub(r"(?i)^\s*(?:released|published)(?: on)?\s*[:\-–—]\s*", " ", said)
    return said


DATES = re.compile(
    r"\b(?P<iso>\d{4}[-/]\d{2}[-/]\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?\b"
    r"|\b(?P<dmy>\d{1,2}[./]\d{1,2}[./]\d{4})\b"
    r"|\b(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?P<m1>[A-Za-z]{3,9})\.?,?\s+(?P<y1>\d{4})\b"
    r"|\b(?P<m2>[A-Za-z]{3,9})\.?\s+(?P<d2>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y2>\d{4})\b"
)


def date_of(found):
    try:
        if found["iso"]:
            y, m, d = (int(x) for x in re.split(r"[-/]", found["iso"]))
        elif found["dmy"]:
            a, b, y = (int(x) for x in re.split(r"[./]", found["dmy"]))
            d, m = (a, b) if a > 12 or "." in found["dmy"] else (b, a)
        elif found["day"]:
            d, m, y = int(found["day"]), MONTHS.get(found["m1"][:3].lower()), int(found["y1"])
        else:
            d, m, y = int(found["d2"]), MONTHS.get(found["m2"][:3].lower()), int(found["y2"])
        return date(y, m, d) if m else None
    except (ValueError, TypeError):
        return None


def cut(text):
    if len(text) <= LINE_MAX:
        return text
    return text[: LINE_MAX - 1].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


def version_of(tag, repo=""):
    """The version a tag names, as people write it: ``v1.2.3``, ``n8n@3.7.9`` and
    ``solidcraft-0.78.0`` are 1.2.3, 3.7.9 and 0.78.0; a tag that is not one (``nightly``,
    ``release-2026-12``) is shown as it is."""
    shown = tag
    name = repo.rpartition("/")[2]
    if name:
        shown = re.sub(rf"^{re.escape(name)}[@-]", "", shown, flags=re.IGNORECASE)
    shown = re.sub(r"^[vV](?=\d)", "", shown)
    return (shown if shown[:1].isdigit() else tag)[:40]


# --- time ---


def stamp(at):
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def moment(text):
    try:
        return (
            datetime.fromisoformat(text.replace("Z", "+00:00")) if isinstance(text, str) else None
        )
    except ValueError:
        return None


def age(at, then):
    seconds = max(int((at - then).total_seconds()), 0)
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            return f"{seconds // size} {unit} ago"
    return "just now"


def ago(at, then):
    """The age in words, for a question."""
    seconds = max(int((at - then).total_seconds()), 0)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"


# --- the block ---


def publish_block(ctx, repos, wrong, data):
    if not repos and not wrong:
        ctx.remove_surface(BLOCK)
        return
    rows = []
    for repo in repos:
        rows.append(row_of(ctx, repo, data.get(key_of(repo))))
    rows.sort(key=lambda r: r[0], reverse=True)  # newest first
    items = [item for _, item in rows]
    items += [
        {"title": text, "caption": "Write it as owner/name", "failed": True} for text in wrong
    ]
    shown = {"id": "root", "component": "List", "title": "Releases", "items": items}
    if len(items) > SHOW_FIRST:
        shown["showFirst"] = SHOW_FIRST
    ctx.publish_surface(
        "glance", [shown], surface_id=BLOCK, expires_at=stamp(ctx.at + timedelta(hours=STAY_HOURS))
    )


def row_of(ctx, repo, data):
    """``(sort key, row)``: the release's moment, then a repository with none, then one that failed
    and has nothing read, last."""
    if data is None or not (data["has_release"] or data["error"]):
        return ("", 1), {"title": repo, "caption": "No releases yet"}
    then = moment(data.get("published_at"))
    row = {"title": repo}
    if data["has_release"]:
        row["title"] = f"{repo} · {version_of(data['tag'], repo)}"
        row["address"] = data["url"]
        said = [age(ctx.at, then)] if then is not None else []
        said += [data["line"]] if data["line"] else []
        if said:  # the age first: a long line is cut short at the end, never the age
            row["caption"] = " · ".join(said)
    if data["error"]:
        row["caption"] = data["error"]
        row["failed"] = True
    return (data.get("published_at") or "", 0), row


# --- the head of a note ---


def head_id(note_id):
    return f"plugin:{ID}:object.head:{note_id}"


def head_card(repo, data):
    """The card: the repository, ``Following`` and its latest version with how long ago, and Stop
    on a line of its own (the card must fit the 288 points of a note's side column)."""
    news = data["has_release"] if data else False
    said = (
        f"Following · {version_of(data['tag'], repo)} ·" if news else "Following · no releases yet"
    )
    meta = [{"id": "said", "component": "Text", "variant": "caption", "text": said}]
    if news and moment(data.get("published_at")) is not None:
        meta.append(
            {"id": "when", "component": "Time", "style": "relative", "value": data["published_at"]}
        )
    else:
        meta[0]["text"] = said.removesuffix(" ·")
    stop = {"event": {"name": f"{ID}.stop", "context": {"repo": repo}}}
    title = {"id": "title", "component": "Text", "variant": "title", "text": repo}
    root = {
        "id": "root",
        "component": "Column",
        "gap": "tight",
        "children": ["title", "meta", "stop"],
    }
    row = {"id": "meta", "component": "Row", "gap": "tight", "children": [m["id"] for m in meta]}
    button = {"id": "stop", "component": "Button", "child": "stop_label", "action": stop}
    return [
        root,
        title,
        row,
        *meta,
        button,
        {"id": "stop_label", "component": "Text", "text": "Stop"},
    ]


def put_head(ctx, note_id, repo, data):
    """The head card on a note: whether it is there now. Another plugin's head is left alone, and a
    note that is gone has none."""
    try:
        ctx.publish_surface(
            "object.head", head_card(repo, data), surface_id=head_id(note_id),
            target_object_id=note_id,
        )  # fmt: skip
    except ctx.HeadTaken:
        return False
    except (ctx.ToolError, LookupError):
        return False
    return True


def take_down(ctx, row):
    with contextlib.suppress(ctx.ToolError):
        ctx.remove_surface(head_id(row.data["note_id"]))
    ctx.delete_record("heads", row.id)


def sync_heads(ctx, repos, data):
    """Bring each head to what was read, and take down those of a repository no longer followed."""
    keys = {key_of(r): r for r in repos}
    for row in all_of(ctx, "heads"):
        repo = keys.get(key_of(row.data["repo"]))
        if repo is None or not put_head(ctx, row.data["note_id"], repo, data.get(key_of(repo))):
            take_down(ctx, row)


# --- the runs ---


def refresh(ctx):
    repos, wrong = followed(ctx)
    data = read(ctx, repos) if repos else {}
    publish_block(ctx, repos, wrong, data)
    sync_heads(ctx, repos, data)
    if not repos:
        return None
    failing = sum(1 for d in data.values() if d["error"])
    said = (
        f"Read the releases of {len(repos)} {'repository' if len(repos) == 1 else 'repositories'}"
    )
    return {"done": said + (f", {failing} could not be read" if failing else "")}


def noticed(ctx, note_id):
    """A note was written or captured: ask once about each repository it links that is new."""
    note = ctx.get_object(note_id) if isinstance(note_id, str) else None
    if not note or note.get("kind") != "note" or note.get("archived_at"):
        return None
    links = links_in(note)
    if not links:
        return None
    mine = {key_of(r) for r in followed(ctx)[0]}
    known = {key_of(r.data["repo"]) for r in all_of(ctx, "asked")}
    asked = []
    for repo in links:
        if key_of(repo) in mine or key_of(repo) in known or len(asked) >= MAX_ASKS:
            continue
        data = read(ctx, [repo])[key_of(repo)]
        if not data["has_release"]:  # nothing to follow yet, or GitHub said nothing: next save
            continue
        then = moment(data.get("published_at"))
        detail = f"Latest: {version_of(data['tag'], repo)}" + (
            f", {ago(ctx.at, then)}" if then else ""
        )
        question = ctx.ask_human(
            f"Follow releases of {repo}?\n{detail}",
            {
                "type": "choice",
                "options": [
                    {"label": "Follow releases", "value": FOLLOW},
                    {"label": "No", "value": NO},
                ],
            },  # fmt: skip
            expires_in_hours=ASK_DAYS * 24,
        )
        ctx.put_record(
            "asked",
            {
                "repo": repo,
                "node_id": question["node_id"],
                "note_id": note_id,
                "status": "pending",
                "at": stamp(ctx.at),
            },  # fmt: skip
            record_id=f"{ID}:ask:{question['node_id']}",
        )
        asked.append(repo)
    return {"done": f"Asked whether to follow {', '.join(asked)}"} if asked else None


def answered(ctx, payload):
    held = next(
        (r for r in all_of(ctx, "asked") if r.data["node_id"] == payload.get("node_id")), None
    )
    if held is None:
        return None
    ask, repo = held.data, held.data["repo"]
    if payload.get("answer") != FOLLOW:
        ctx.put_record("asked", {**ask, "status": "no"}, record_id=held.id)
        return {"done": f"Will not ask about {repo} again"}
    repos, wrong = followed(ctx)
    if key_of(repo) not in {key_of(r) for r in repos}:
        if len(repos) + len(wrong) >= MAX_REPOS:
            raise ReleasesError(f"You already follow {MAX_REPOS} repositories: stop one first")
        repos.append(repo)
        ctx.set_config("repositories", [*repos, *wrong])
    ctx.put_record("asked", {**ask, "status": "followed"}, record_id=held.id)
    data = read(ctx, repos)
    publish_block(ctx, repos, wrong, data)
    if put_head(ctx, ask["note_id"], repo, data.get(key_of(repo))):
        ctx.put_record(
            "heads", {"repo": repo, "note_id": ask["note_id"]},
            record_id=f"{ID}:head:{ask['note_id']}", target_object_id=ask["note_id"],
        )  # fmt: skip
    return {"done": f"Following the releases of {repo}"}


def stop(ctx, payload):
    """Stop pressed on a head: unfollow that repository and take its heads away."""
    repo = repo_of((payload or {}).get("repo"))
    if repo is None:
        return None
    repos, wrong = followed(ctx)
    rest = [r for r in repos if key_of(r) != key_of(repo)]
    if len(rest) != len(repos):
        ctx.set_config("repositories", [*rest, *wrong])
    for row in all_of(ctx, "heads"):
        if key_of(row.data["repo"]) == key_of(repo):
            take_down(ctx, row)
    publish_block(ctx, rest, wrong, {k: v.data for k, v in held_releases(ctx).items()})
    return {"done": f"Stopped following {repo}"}


def held_releases(ctx):
    return {r.data["repo"].lower(): r for r in all_of(ctx, "release")}
