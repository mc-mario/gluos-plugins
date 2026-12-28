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
uv run scripts/check.py --core <core> [--base origin/main]   # manifests, folder names, no import of glueos, versions raised
uv run --project <core>/server pytest tests/                 # the plugins' tests, inside the core
python3 scripts/release.py --dry-run                         # the tarballs into dist/ and the index it would publish
```

On `main`, CI runs `scripts/release.py`: a tag `<id>-v<version>` and a release with `<id>-<version>.tar.gz` for each
new version, and `index.json` on the `index` branch.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).
