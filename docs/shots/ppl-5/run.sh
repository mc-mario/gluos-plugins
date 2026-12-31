#!/usr/bin/env bash
# The visual check of PPL.5, with the core's scripts: README.md says what each shot is.
#
#   docs/shots/ppl-5/run.sh <core checkout> <out dir>
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run.sh <core checkout> <out dir>}" && pwd)"
out="$(mkdir -p "${2:?usage: run.sh <core checkout> <out dir>}" && cd "$2" && pwd)"
work="$(mktemp -d "${TMPDIR:-/tmp}/markets-shots.XXXXXX")"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
python3 -I "$here/stub.py" "$port" &
stub_pid=$!
trap 'kill "$stub_pid" 2>/dev/null; rm -rf "$work"' EXIT
mkdir -p "$work/plugins" && cp -R "$here/../../../plugins/markets" "$work/plugins/"
# the quote service is a stub on this machine: the fence would close it to a plugin
export GLUEOS_TIMEZONE=Europe/Madrid GLUEOS_USER_PLUGINS_DIR="$work/plugins" GLUEOS_PLUGIN_FENCE=none
export STUB_URL="http://127.0.0.1:$port"
for _ in $(seq 1 20); do curl -fs "$STUB_URL/__ok/none" >/dev/null && break; sleep 0.2; done
"$core/scripts/web-check.sh" --seed "$here/seed.sh" -- node "$core/scripts/shoot.mjs" \
  --url '$APP_URL/#/' --out "$out" --name markets --height 1000 --steps "$here/steps-home.json"
