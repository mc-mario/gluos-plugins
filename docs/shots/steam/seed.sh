#!/usr/bin/env bash
# Sourced by the core's scripts/web-check.sh (it sees $SERVER_URL): the steam plugin on, with a fake key and
# the stub's profile, its three blocks on Home, and one refresh so every block has been drawn.
set -euo pipefail
api="$SERVER_URL/api/v1"
call() { curl -fsS -X "$1" -H 'Content-Type: application/json' ${3:+-d "$3"} "$api/$2"; }

call POST plugins/steam/enable '{"config":{"api_key":"0123456789abcdef0123456789abcdef","profile":"76561198000000001"}}' >/dev/null
call PUT settings/home.layout '{"blocks":[
  {"id":"core:greeting","size":"wide","show":"always"},
  {"id":"plugin:steam:profile","size":"small","show":"always"},
  {"id":"plugin:steam:recent","size":"medium","show":"always"},
  {"id":"plugin:steam:activity","size":"medium","show":"always"}]}' >/dev/null
call POST actions '{"userAction":{"name":"steam.refresh","surfaceId":"core-glance","context":{}}}' >/dev/null || true  # a bad key fails the run (a 502): the blocks still say why
echo "steam on, blocks added"
