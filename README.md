# Gluos plugins

The plugins Gluos ships, kept apart from the core ([mc-mario/gluos](https://github.com/mc-mario/gluos)) so they can be
improved, released and updated on their own, and so others can send their own.

```
plugins/<id>/            one folder per plugin: plugin.json, handler.py and/or prompt.md, README.md
plugins/examples/<id>/   small plugins that show one idea each
```

How a plugin is written (manifest, handler, prompt, capabilities) is the core's `docs/EXTENDING.md`.

## Install and update

Gluos lists what this repo has released and installs or updates a plugin in one click (block `MKT` of the core's
roadmap). Only what is merged here is listed: a plugin's code runs inside the Gluos server, so every plugin is
reviewed before it reaches an install.

## Status

Moving here from the core. Until `MKT.7` merges, the core's `plugins/` is still the source of truth and this repo
is synced from it; send changes to the core until then.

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
