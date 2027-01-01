# AGENTS.md — Gluos Plugins

Operating rules for agents working on `mc-mario/gluos-plugins`. This repository is **public**: treat every commit, branch name, manifest, test, doc, and release tarball as permanently visible to anyone.

---

## 1. Privacy and secrets (mandatory)

- **No secrets or credentials**: never commit API keys, tokens, passwords, private keys, `.env`, `.p8`, `.pem`, `.key`, `.db`, or cookies. Use obviously fake placeholders in tests and docs (`"example-token"`, `"0123456789abcdef"`).
- **No personal emails or real names in Git**: commit using GitHub's noreply address (`mc-mario@users.noreply.github.com`), never personal or work email addresses.
- **No real infrastructure or private domains**: never write real LAN IPs (e.g. `192.168.10.*`), Tailscale `100.*` addresses, internal hostnames, or personal domains (e.g. `mc-mario.dev`, `gluos.app`) in manifests, READMEs, tests, comments, or branch names. Use RFC 5737 / RFC 2606 examples (`http://192.168.1.20:<port>`, `https://service.example.com`).
- **Scan before pushing**: check changed files for accidental tokens, emails, IPs, or personal paths, and run `scripts/check.py` (which invokes `scripts/security.py`).

## 2. Repository hygiene

- **No committed screenshots**: do not commit PNG/JPEG/WebP screenshots under `docs/shots/` (ignored by `.gitignore`). Keep only reproducible scripts (`README.md`, `seed.sh`, `run.sh`, `steps-*.json`, `stub.py`). Plugin `mark.svg`/`mark.png` icons (<= 64 KB) and small test fixtures under `tests/fixtures/` are fine.
- **Keep branches clean**: only `main` and `index` are long-lived branches. Delete feature branches once merged. Never include personal hostnames or subdomains in branch names.
- **No slop or stray files**: no `.DS_Store`, `__pycache__`, `dist/`, debug prints, or dead files. Keep PRs focused on one plugin or tooling change.

## 3. Plugin quality and security

- **One plugin per PR** under `plugins/<id>/`; folder name must match `id` in `plugin.json`.
- **Bump `version` (semver)** in `plugin.json` on every user-facing change; a new capability or removed setting is a major bump.
- **Minimal capabilities and declared hosts**: ask only for capabilities actually used, and name every external host called in `plugin.json` (`description`, `oauth`, or setting defaults) so `scripts/security.py` passes cleanly without extra exceptions.
- **Standard library + `ctx` only**: never import `glueos` from a plugin handler.
- **Release tarballs are immutable public artifacts**: double-check `plugin.json`, `README.md`, and `handler.py` before tagging or releasing — a secret or personal domain inside a release `.tar.gz` stays out of git history checks unless scrubbed from Releases and `index.json` too.

## 4. Verification before PR

With a checkout of `mc-mario/gluos` at the commit in `core.lock` (`<core>`):

```bash
uv run scripts/check.py --core <core> --base origin/main
uv run --project <core>/server ruff check scripts tests && uv run --project <core>/server ruff format --check scripts tests
uv run --project <core>/server pytest tests/
```
