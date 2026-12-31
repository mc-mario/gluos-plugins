#!/usr/bin/env bash
# The visual check of PPL.7 (a game's card in a note), with the core's scripts: README.md says what each shot is.
#
#   docs/shots/steam/run-note.sh <core checkout> <out dir> [only the states whose name matches this: card nocard menu]
#
# As run.sh: the plugin copied with its address pointed at stub.py (scenario "notes"), a throwaway Gluos with the
# handler in the server's process, no real Steam call. seed-notes.sh makes the notes and writes their ids to a file
# that the steps read through $IDS_FILE.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run-note.sh <core checkout> <out dir>}" && pwd)"
out="$(mkdir -p "${2:?usage: run-note.sh <core checkout> <out dir> [states]}" && cd "$2" && pwd)"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/steam-note-shots.XXXXXX")"
stub_pid=""
cleanup() { [[ -n $stub_pid ]] && kill "$stub_pid" 2>/dev/null; rm -rf "$tmp"; }
trap cleanup EXIT

port="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
mkdir -p "$tmp/plugins/steam"
cp "$here/../../../plugins/steam/"* "$tmp/plugins/steam/"
sed -i "s#^API = .*#API = \"http://127.0.0.1:$port\"#" "$tmp/plugins/steam/handler.py"
python3 "$here/stub.py" "$port" notes & stub_pid=$!
sleep 1
export IDS_FILE="$tmp/ids" ONLY="${3:-.}"
GLUEOS_TIMEZONE=Europe/Madrid GLUEOS_PLUGIN_FENCE=none GLUEOS_USER_PLUGINS_DIR="$tmp/plugins" \
  "$core/scripts/web-check.sh" --worker --seed "$here/seed-notes.sh" -- bash -c '
    set -euo pipefail
    id() { sed -n "${1}p" "$IDS_FILE"; }
    shoot() { [[ $2 =~ $ONLY ]] || return 0; node "'"$core"'/scripts/shoot.mjs" --url "\$APP_URL/#/o/$(id "$1")" --out "'"$out"'" --name "$2" --height 1100 "${@:3}"; }
    shoot 1 card --steps "'"$here"'/steps-card.json"
    shoot 2 nocard --steps "'"$here"'/steps-card.json"
    shoot 3 menu --steps "'"$here"'/steps-menu.json"
  '
