#!/usr/bin/env bash
# The visual check of PPL.6, with the core's scripts: README.md says what each shot is.
#
#   docs/shots/steam/run.sh <core checkout> <out dir> [playing offline private key]
#
# It copies the plugin to a temporary folder with its one address (API) pointed at stub.py on this
# machine, and runs a throwaway Gluos on it with the handler in the server's own process (no fence), so
# the plugin on disk is never changed and no real Steam call is made.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run.sh <core checkout> <out dir> [scenario...]}" && pwd)"
out="$(mkdir -p "${2:?usage: run.sh <core checkout> <out dir>}" && cd "$2" && pwd)"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/steam-shots.XXXXXX")"
stub_pid=""
cleanup() { [[ -n $stub_pid ]] && kill "$stub_pid" 2>/dev/null; rm -rf "$tmp"; }
trap cleanup EXIT

scenarios=("${@:3}")
[[ ${#scenarios[@]} -gt 0 ]] || scenarios=(playing offline private key)
for scenario in "${scenarios[@]}"; do
  port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
  rm -rf "$tmp/plugins" && mkdir -p "$tmp/plugins/steam"
  cp "$here/../../../plugins/steam/"* "$tmp/plugins/steam/"
  sed -i "s#^API = .*#API = \"http://127.0.0.1:$port\"#" "$tmp/plugins/steam/handler.py"
  python3 "$here/stub.py" "$port" "$scenario" & stub_pid=$!
  sleep 1
  GLUEOS_TIMEZONE=Europe/Madrid GLUEOS_PLUGIN_FENCE=none GLUEOS_USER_PLUGINS_DIR="$tmp/plugins" \
    "$core/scripts/web-check.sh" --seed "$here/seed.sh" -- node "$core/scripts/shoot.mjs" \
    --url '$APP_URL/#/' --out "$out" --name "$scenario" --height 1500 --steps "$here/steps-home.json"
  kill "$stub_pid"; stub_pid=""
done
