# Gluos plugins

The plugins Gluos ships, kept apart from the core ([mc-mario/gluos](https://github.com/mc-mario/gluos)) so they can be
improved, released and updated on their own, and so others can send their own.

```
plugins/<id>/            one folder per plugin: plugin.json, handler.py and/or prompt.md, README.md
plugins/examples/<id>/   small plugins that show one idea each (the list folds them under Examples)
```

How a plugin is written (manifest, handler, prompt, capabilities) is the core's `docs/EXTENDING.md`.

## Install and update

Gluos lists what this repo has released and installs or updates a plugin in one click (block `MKT` of the core's
roadmap). Only what is merged here is listed: a plugin's code runs inside the Gluos server, so every plugin is
reviewed before it reaches an install.

## How the core gets them

The core carries no plugin: this repo is where they live and change. The core's `plugins.lock` pins one release of
each plugin its image ships; `scripts/plugins-lock.sh` there raises it to the newest releases, and
`scripts/fetch-plugins.sh` fills a checkout's `plugins/` with what it pins. The core's own tests use small fixture
plugins and copies of the manifests the lock pins (`schemas/vectors/plugin-manifest/valid/<id>.json`, checked
against each pinned release by `tests/test_manifest_vectors_shipped.py`); the tests of the plugins themselves are
here.

## Working on a plugin

`core.lock` names the core commit the plugins are checked and tested against. With a checkout of the core at that
commit (`<core>`):

```
uv run scripts/check.py --core <core> [--base origin/main]   # manifests, folder names, no import of glueos, security checks, versions raised
uv run --project <core>/server pytest tests/                 # the plugins' tests, inside the core
python3 scripts/release.py --dry-run                         # the tarballs into dist/ and the index it would publish
```

On `main`, CI runs `scripts/release.py`: a tag `<id>-v<version>` and a release with `<id>-<version>.tar.gz` for each
new version, and `index.json` on the `index` branch.

## Security checks

A plugin's code runs inside the Gluos server, with its reach: capabilities stop mistakes, they are not a sandbox.
So a plugin is reviewed before it merges, in two halves. The first half is static: `scripts/check.py` reads every
Python file of every plugin with `ast` (`scripts/security.py`), never running it, and a plugin's own `mark.svg` or
`mark.png`, and reports each finding as `plugins/<id>/<file>:<line>: <check>: <reason>`. The second half is a model
review that Gluos runs on the pull request with these findings in hand (the core's `COR.127`).

| Check | What it finds |
| --- | --- |
| `environ` | reads of `os.environ`, `os.getenv` or `/proc` |
| `process` | `subprocess`, `pty`, `multiprocessing`, `os.system`, `os.exec*`, `os.spawn*`, `os.fork`, `os.kill` |
| `raw` | `socket`, `ctypes`, `cffi`, `mmap`, asyncio's raw connections |
| `network` | a call through `urllib`, `http.client`, `httpx`, `requests` or `websockets` to a host written in the file that the manifest does not name |
| `dynamic-code` | `eval`, `exec` or `compile` of a string not written in the file, `__import__` or `importlib` of a name not written in it |
| `open-path` | `open()` or a `Path` read or write of an absolute path, of `..`, or of another plugin's files |
| `unpickle` | `pickle`, `marshal` (and `dill`, `shelve`) loads |
| `decoded-code` | code decoded with `base64`, `binascii`, `codecs`, `bytes.fromhex` or `zlib` (or gzip, bz2, lzma), then run |
| `mark` | a `mark.svg` or `mark.png` over 64 KB, a PNG without its signature, an SVG that is not well-formed or has a `<script>` or `<foreignObject>`, an `on…` attribute, an `href` that is not a `#id` of the same document, a `url(...)` or `@import` reaching outside it, or an `xml-stylesheet` |

A check says nothing of a value only known at run time, such as a host or a path from a setting or passed through
another function: the model review reads the rest. A manifest names a host by writing an address of it anywhere
(its description, its `oauth` addresses, a setting's default), as CONTRIBUTING asks. Every finding is an error.
The manifest schema has no field to declare one as intended, so the few a shipped plugin needs are listed in
`check.py` (`ALLOWED`, `ALLOWED_HOSTS`), each with its reason; an exception nothing needs any more is an error too.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).
