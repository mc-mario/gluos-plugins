"""The static half of the plugin reviewer: what a plugin's Python files do outside what ctx gives
them, read with ast and never run. A plugin is trusted in-process code (the core's
docs/EXTENDING.md §2): these checks point a reviewer at what to look at, they are not a sandbox.

A check says nothing of a value only known at run time (a host or a path passed in from a setting
or through another function): the model review that follows (the core's COR.127) reads the rest."""

import ast
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from xml.parsers import expat

REASONS = {
    "environ": "reads the environment or /proc; what a plugin needs comes through ctx",
    "process": "starts or controls other processes",
    "raw": "opens raw sockets, shared memory or native code",
    "network": "calls {detail}, a host its manifest does not name",
    "dynamic-code": "runs code, or imports a module, whose text is not written in the file",
    "open-path": "opens a file outside its own folder",
    "unpickle": "loads pickled or marshalled data, which can run code",
    "decoded-code": "runs code it decoded (base64, zlib, hex)",
    "mark": "{detail}",
}

ENVIRON = {"os.environ", "os.environb", "os.getenv", "os.getenvb"}
PROCESS_MODULES = {"subprocess", "pty", "multiprocessing"}
PROCESS_CALLS = re.compile(
    r"^(os\.(system|popen|fork|forkpty|posix_spawnp?|exec\w*|spawn\w*|kill|killpg)"
    r"|asyncio\.create_subprocess_\w+|concurrent\.futures\.ProcessPoolExecutor)$"
)
RAW_MODULES = {"socket", "socketserver", "ctypes", "_ctypes", "cffi", "mmap"}
RAW_CALLS = {"asyncio.open_connection", "asyncio.open_unix_connection", "asyncio.start_server"}
UNPICKLE = re.compile(
    r"^((pickle|_pickle|cPickle|dill|cloudpickle|marshal)\.(load|loads|Unpickler)|shelve\.open)$"
)
DECODERS = re.compile(
    r"^(base64\.\w*decode\w*|binascii\.(a2b_\w+|unhexlify)|codecs\.decode|bytes\.fromhex"
    r"|(zlib|gzip|bz2|lzma)\.decompress)$"
)
RUN_CODE = {"eval", "exec", "compile"}
IMPORT_BY_NAME = {"__import__", "importlib.import_module", "importlib.__import__"}
OPEN_CALLS = {"open", "io.open", "os.open", "codecs.open"}
PATH_METHODS = {"open", "read_text", "read_bytes", "write_text", "write_bytes"}
PATH_TYPES = {"pathlib.Path", "pathlib.PurePath", "pathlib.PosixPath", "pathlib.PurePosixPath"}
NETWORK_MODULES = {"urllib", "http", "httpx", "requests", "websockets", "aiohttp"}
NETWORK_CALLS = re.compile(
    r"^(urllib\.request\.(urlopen|Request)|(httpx|requests|aiohttp)\.\w+"
    r"|websockets(\.\w+)*\.connect)$"
)
METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream"}
HOST_FIRST = {"http.client.HTTPConnection", "http.client.HTTPSConnection"}

CUT = "\0"  # ends a string whose rest is only known at run time
URL_HOST = re.compile(r"^(?:https?|wss?)://([A-Za-z0-9.-]+)(\0?)", re.IGNORECASE)
MANIFEST_URL = re.compile(r"(?:https?|wss?)://([A-Za-z0-9.-]+)", re.IGNORECASE)

MARK_LIMIT = 64 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SAME_DOCUMENT = re.compile(r"^#[A-Za-z_][\w.:-]*$")
SVG_URL = re.compile(r"url\(\s*['\"]?\s*([^'\")\s]*)", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    rule: str
    detail: str = ""  # the host, for network; what is wrong, for mark

    def text(self, root: Path) -> str:
        reason = REASONS[self.rule].format(detail=self.detail)
        where = (
            f"{self.path.relative_to(root)}:{self.line}"
            if self.line
            else self.path.relative_to(root)
        )
        return f"{where}: {self.rule}: {reason}"


def _string(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _is_self(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "self"


def _assigned(nodes: Iterable[ast.AST]) -> dict[str, list[ast.expr]]:
    """Each name bound by an assignment in ``nodes``, with every value it is given."""
    found: dict[str, list[ast.expr]] = defaultdict(list)
    for n in (n for node in nodes for n in ast.walk(node)):
        if isinstance(n, ast.Assign):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    found[target.id].append(n.value)
                elif isinstance(target, ast.Tuple) and isinstance(n.value, ast.Tuple):
                    for t, v in zip(target.elts, n.value.elts, strict=False):
                        if isinstance(t, ast.Name):
                            found[t.id].append(v)
        elif (
            isinstance(n, ast.AnnAssign | ast.NamedExpr)
            and n.value is not None
            and isinstance(n.target, ast.Name)
        ):
            found[n.target.id].append(n.value)
    return found


class Reader:
    """One Python file of a plugin, read once: the names its imports bind and the strings its
    names hold, then each finding as (line, rule)."""

    def __init__(self, tree: ast.Module, plugin_id: str, hosts: set[str]) -> None:
        self.tree, self.plugin_id, self.hosts = tree, plugin_id, hosts
        self.imported: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    bound = a.asname or a.name.split(".")[0]  # import a.b binds a
                    self.imported[bound] = a.name if a.asname else bound
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for a in node.names:
                    self.imported[a.asname or a.name] = f"{node.module}.{a.name}"
        self.module = _assigned(s for s in tree.body if isinstance(s, ast.Assign))
        self.local: dict[str, list[ast.expr]] = {}
        self.attributes: dict[str, list[ast.expr]] = defaultdict(list)  # self.<name> = ...
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Attribute) and _is_self(t.value):
                        self.attributes[t.attr].append(n.value)
        self.networked = bool({q.split(".")[0] for q in self.imported.values()} & NETWORK_MODULES)

    def qualify(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.imported.get(node.id, node.id)
        if isinstance(node, ast.Attribute) and (base := self.qualify(node.value)):
            return f"{base}.{node.attr}"
        return None

    def value_of(self, node: ast.expr) -> ast.expr | None:
        """The one value a name (or ``self.<name>``) is given in its function or module."""
        if isinstance(node, ast.Name):
            values = self.local.get(node.id) or self.module.get(node.id) or []
        elif isinstance(node, ast.Attribute) and _is_self(node.value):
            values = self.attributes.get(node.attr, [])
        else:
            values = []
        return values[0] if len(values) == 1 else None

    def text(self, node: ast.expr | None, depth: int = 0) -> str | None:
        """The start of the string an expression makes, as far as the file writes it."""
        if node is None or depth > 8:
            return None
        if (literal := _string(node)) is not None:
            return literal
        if isinstance(node, ast.Name | ast.Attribute):
            return self.text(self.value_of(node), depth + 1)
        if isinstance(node, ast.JoinedStr):
            out = ""
            for part in node.values:
                piece = _string(part)
                if isinstance(part, ast.FormattedValue):
                    piece = self.text(part.value, depth + 1)
                if piece is None:
                    return out + CUT if out else None
                out += piece
                if out.endswith(CUT):
                    return out
            return out
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.text(node.left, depth + 1)
            if left is None or left.endswith(CUT):
                return left
            return left + (self.text(node.right, depth + 1) or CUT)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"format", "strip", "rstrip", "removesuffix"}
        ):
            start = self.text(node.func.value, depth + 1)
            return start.split("{")[0] + CUT if start and "{" in start else start
        return None

    def decoded(self, node: ast.expr, depth: int = 0) -> bool:
        """Whether ``node`` is, or is built from, something a decoder returned."""
        for n in ast.walk(node):
            if isinstance(n, ast.Call) and DECODERS.match(self.qualify(n.func) or ""):
                return True
            if isinstance(n, ast.Name) and depth < 8:
                values = self.local.get(n.id) or self.module.get(n.id) or []
                if any(self.decoded(v, depth + 1) for v in values):
                    return True
        return False

    def findings(self, node: ast.AST | None = None) -> Iterator[tuple[int, str]]:
        """(line, rule), the rule ``network:<host>`` for a call to an undeclared host."""
        node = node or self.tree
        outer = self.local
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            self.local = _assigned([node])
        for rule in self.rules(node):
            yield getattr(node, "lineno", 0), rule
        for child in ast.iter_child_nodes(node):
            yield from self.findings(child)
        self.local = outer

    def rules(self, node: ast.AST) -> Iterator[str]:
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
            tops = {(n or "").split(".")[0] for n in names}
            if tops & PROCESS_MODULES:
                yield "process"
            if tops & RAW_MODULES:
                yield "raw"
        elif (isinstance(node, ast.Name | ast.Attribute) and self.qualify(node) in ENVIRON) or (
            (literal := _string(node)) is not None
            and (literal == "/proc" or literal.startswith("/proc/"))
        ):
            yield "environ"
        elif isinstance(node, ast.Call):
            yield from self.call(node)

    def call(self, node: ast.Call) -> Iterator[str]:
        name = self.qualify(node.func) or ""
        first = node.args[0] if node.args else None
        if PROCESS_CALLS.match(name):
            yield "process"
        if name in RAW_CALLS:
            yield "raw"
        if UNPICKLE.match(name):
            yield "unpickle"
        if name in RUN_CODE and first is not None:
            if self.decoded(first):
                yield "decoded-code"
            elif _string(first) is None:
                yield "dynamic-code"
        if name in IMPORT_BY_NAME and _string(first) is None:
            yield "dynamic-code"
        if name == "importlib.util.spec_from_file_location" and len(node.args) > 1:
            yield "dynamic-code"
        if (path := self.opened(node, name)) is not None and self.outside(path):
            yield "open-path"
        if (host := self.host(node, name)) and host not in self.hosts:
            yield f"network:{host}"

    def opened(self, node: ast.Call, name: str) -> ast.expr | None:
        if name in OPEN_CALLS and node.args:
            return node.args[0]
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in PATH_METHODS:
            return func.value if self.is_path(func.value) else None
        return None

    def path_parts(self, node: ast.expr) -> tuple[ast.expr | None, list[ast.expr]]:
        """The ``Path(...)`` a path expression is built on (``/``, ``.parent``, ``.with_name()``,
        through a name), and every expression on the way."""
        seen: list[ast.expr] = []
        for _ in range(16):
            seen.append(node)
            if isinstance(node, ast.Call) and self.qualify(node.func) in PATH_TYPES:
                return node, seen
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                node = node.left
            elif isinstance(node, ast.Attribute):
                node = node.value
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                node = node.func.value
            elif isinstance(node, ast.Name) and (value := self.value_of(node)) is not None:
                node = value
            else:
                break
        return None, seen

    def is_path(self, node: ast.expr) -> bool:
        return self.path_parts(node)[0] is not None

    def outside(self, path: ast.expr) -> bool:
        """An absolute path written in the file, or one that climbs out or into another plugin."""
        root, seen = self.path_parts(path)
        start = (root.args[0] if root.args else None) if root is not None else path
        begins = self.text(start) or ""
        if begins.startswith(("/", "~")) and not begins.startswith("/proc"):  # /proc: environ
            return True
        for n in (n for expr in seen for n in ast.walk(expr)):
            parts = re.split(r"[\\/]", _string(n) or "")
            if ".." in parts:
                return True
            other = parts[parts.index("plugins") + 1] if "plugins" in parts[:-1] else ""
            if other not in {"", self.plugin_id}:
                return True
        return False

    def host(self, node: ast.Call, name: str) -> str | None:
        """The host a network call reaches, when the file writes it."""
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        if name in HOST_FIRST:
            text = self.text(node.args[0] if node.args else keywords.get("host"))
            host = (text or "").split(":")[0]
            return host.lower() if host and CUT not in host else None
        method = isinstance(node.func, ast.Attribute) and node.func.attr in METHODS
        if not (NETWORK_CALLS.match(name) or (self.networked and method)):
            return None
        at = 1 if name.rsplit(".", 1)[-1] in {"request", "stream"} else 0
        given = node.args[at] if len(node.args) > at else None
        given = given or keywords.get("url") or keywords.get("base_url") or keywords.get("uri")
        match = URL_HOST.match(self.text(given) or "")
        if not match:
            return None
        host, cut = match.group(1).lower().rstrip("."), match.group(2)
        # "https://api." + x leaves the host open; "https://api.trakt.tv" + path does not
        if not NETWORK_CALLS.match(name) and "." not in host:  # a dict's .get("https://x")
            return None
        return None if cut and ("." not in host or host.endswith("-")) else host


def manifest_hosts(manifest_text: str) -> set[str]:
    """The hosts a manifest names: its oauth addresses, a setting's default or example."""
    return {h.lower().rstrip(".") for h in MANIFEST_URL.findall(manifest_text)}


def _svg_problems(data: bytes) -> list[tuple[int, str]]:
    """(line, what is wrong) for each thing in an SVG that could script, load or link."""
    parser = expat.ParserCreate(namespace_separator=" ")
    found: list[tuple[int, str]] = []
    styles = 0  # how many <style> elements the parser is inside

    def outside(value: str) -> bool:
        return "@import" in value.lower() or any(
            not u.startswith("#") for u in SVG_URL.findall(value)
        )

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal styles
        line, tag = parser.CurrentLineNumber, name.rsplit(" ", 1)[-1]
        if tag.lower() in {"script", "foreignobject"}:
            found.append((line, f"has a <{tag}>"))
        styles += tag.lower() == "style"
        for key, value in attributes.items():
            attribute = key.rsplit(" ", 1)[-1]
            if attribute.lower().startswith("on"):
                found.append((line, f"has an event attribute ({attribute})"))
            elif attribute.lower() == "href" and not SAME_DOCUMENT.match(value):
                found.append((line, f"links outside the document ({attribute}={value!r})"))
            elif outside(value):
                found.append((line, f"loads from outside the document ({attribute}={value!r})"))

    def end(name: str) -> None:
        nonlocal styles
        styles -= name.rsplit(" ", 1)[-1].lower() == "style"

    def text(data: str) -> None:
        if styles and outside(data):
            found.append(
                (parser.CurrentLineNumber, "has a <style> that loads from outside the document")
            )

    def instruction(target: str, data: str) -> None:
        if target.lower() == "xml-stylesheet":
            found.append((parser.CurrentLineNumber, "links a stylesheet (xml-stylesheet)"))

    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.CharacterDataHandler, parser.ProcessingInstructionHandler = text, instruction
    try:
        parser.Parse(data, True)
    except expat.ExpatError as error:
        found.append((error.lineno, f"is not well-formed XML ({expat.ErrorString(error.code)})"))
    return found


def check_mark(folder: Path) -> list[Finding]:
    """A plugin's own mark.svg / mark.png, which every client draws: an image and nothing else."""
    found: list[Finding] = []
    for path in (folder / "mark.svg", folder / "mark.png"):
        if not path.is_file():
            continue
        data = path.read_bytes()
        if len(data) > MARK_LIMIT:
            found.append(Finding(path, 0, "mark", f"is {len(data)} bytes, over 64 KB"))
        elif path.suffix == ".png" and not data.startswith(PNG_SIGNATURE):
            found.append(Finding(path, 0, "mark", "is not a PNG (no PNG signature)"))
        elif path.suffix == ".svg":
            found += [Finding(path, line, "mark", what) for line, what in _svg_problems(data)]
    return found


def check_plugin(folder: Path, plugin_id: str, manifest_text: str) -> list[Finding]:
    hosts = manifest_hosts(manifest_text)
    found: set[Finding] = set(check_mark(folder))
    for path in sorted(folder.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for line, rule in Reader(tree, plugin_id, hosts).findings():
            rule, _, detail = rule.partition(":")
            found.add(Finding(path, line, rule, detail))
    return sorted(found, key=lambda f: (str(f.path), f.line, f.rule))
