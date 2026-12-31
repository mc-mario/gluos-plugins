#!/usr/bin/env bash
# Sourced by the core's scripts/web-check.sh (it sees $SERVER_URL): the steam plugin on, with a fake key and the
# stub's library, and the notes of PPL.7: one with Big Walk's card, one with the card of a game that has no
# achievements, and one with only words, to type @ into. Their ids go to $IDS_FILE, one per line, in that order.
set -euo pipefail
api="$SERVER_URL/api/v1"
call() { curl -fsS -X "$1" -H 'Content-Type: application/json' ${3:+-d "$3"} "$api/$2"; }
note() { # title, text, [view block: label appid]; a block id is unique to its note, as a real one is
  local blocks='{"id":"t1","type":"markdown","text":"'"$2"'"}'
  [[ -z ${3:-} ]] || blocks="$blocks"',{"id":"g'"$RANDOM"'","type":"plugin_view","plugin":"steam","view":"game","label":"'"$3"'","params":{"appid":'"$4"'}}'
  call POST objects '{"kind":"note","title":"'"$1"'","blocks":{"version":1,"blocks":['"$blocks"']}}' |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])' >>"$IDS_FILE"
}

call POST plugins/steam/enable '{"config":{"api_key":"0123456789abcdef0123456789abcdef","profile":"76561198000000001"}}' >/dev/null
: >"$IDS_FILE"
note "Finished Big Walk with Ana" "We finished it at some ungodly hour. The foggy part, shouting at each other over the mic to find each other, is some of the best I have played this year." "Big Walk" 1478500
note "Roboquest, a quick run" "Three runs tonight. No real ending to chase, I just like the guns." "Roboquest" 692890
note "Played something new" "Played a bit of the new one tonight and" 
echo "steam on, notes made"
