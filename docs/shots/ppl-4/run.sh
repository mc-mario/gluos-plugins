#!/usr/bin/env bash
# The visual check of PPL.4, with the core's scripts: README.md says what each shot is.
#
#   docs/shots/ppl-4/run.sh <core checkout> <out dir> [asked|following]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run.sh <core checkout> <out dir> [asked|following]}" && pwd)"
out="$(mkdir -p "${2:?usage: run.sh <core checkout> <out dir>}" && cd "$2" && pwd)"
port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' python3 "$here/stub.py" "$port" &
stub_pid=$!
trap 'kill -- "-$stub_pid" 2>/dev/null || true' EXIT
export STUB_URL="http://127.0.0.1:$port" GLUEOS_PLUGINS_DIR="$here/../../../plugins" GLUEOS_PLUGIN_FENCE=none \
  GLUEOS_EVENT_DEBOUNCE_SEC=0 GLUEOS_TIMEZONE=Europe/Madrid
for state in ${3:-asked following}; do
  export PPL4_STATE=$state
  steps=home; [[ $state == following ]] && steps="home note"
  for part in $steps; do
    "$core/scripts/web-check.sh" --worker --seed "$here/seed.sh" -- node "$core/scripts/shoot.mjs" \
      --url '$APP_URL/#/' --out "$out" --name "$state-$part" --height 1000 --steps "${STEPS:-$here/steps-$part.json}"
  done
done
