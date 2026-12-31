# sourced by scripts/web-check.sh in the core checkout: $server_tmp is the throwaway server's folder.
# GLUOS_PLUGINS=<this repo>/plugins and GLUEOS_PLUGIN_FENCE=none are set by run.sh.
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
(cd "$(git rev-parse --show-toplevel)/server" && uv run python "$here/seed.py" "${GLUEOS_DB:-$server_tmp/glueos.db}")
curl -fsS -X POST "$SERVER_URL/api/v1/plugins/weekly-review/enable" -H 'content-type: application/json' -d '{"config": {}}' >/dev/null && echo enabled
curl -fsS -X PUT "$SERVER_URL/api/v1/settings/places.menu" -H 'content-type: application/json' -d '{"items": ["home", "notes", "weekly-review/week"]}' >/dev/null && echo menu
# the screen is filled by a run: the refresh cron, run now
curl -fsS -X POST "$SERVER_URL/api/v1/plugins/weekly-review/run" -H 'content-type: application/json' -d '{"trigger": "cron:1"}' >/dev/null; echo ran
sleep 3
