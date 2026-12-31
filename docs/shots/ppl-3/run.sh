#!/usr/bin/env bash
# The visual check of PPL.3, with the core's scripts: README.md says what each shot is.
#
#   docs/shots/ppl-3/run.sh <core checkout> <out dir> [home|settings]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run.sh <core checkout> <out dir> [home|settings]}" && pwd)"
out="$(mkdir -p "${2:?usage: run.sh <core checkout> <out dir>}" && cd "$2" && pwd)"
port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
python3 "$here/stub.py" "$port" &
stub_pid=$!
trap 'kill "$stub_pid" 2>/dev/null || true' EXIT
export STUB="http://127.0.0.1:$port" GLUEOS_TIMEZONE=Europe/Madrid
export GLUEOS_PLUGINS_DIR="$here/../../../plugins"
# Unfenced: on a host running as root with no sandbox the uid fence cannot pass the temporary folders.
export GLUEOS_PLUGIN_FENCE="${GLUEOS_PLUGIN_FENCE:-none}"
for part in ${3:-home settings}; do
  "$core/scripts/web-check.sh" --seed "$here/seed.sh" -- node "$core/scripts/shoot.mjs" \
    --url '$APP_URL/#/' --out "$out" --name "$part" --height 1100 --steps "$here/steps-$part.json"
done
