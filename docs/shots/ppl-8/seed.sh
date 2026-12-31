# Sourced by the core's scripts/web-check.sh (it sets $SERVER_URL and, with --worker, $GLUEOS_DB):
# the notes of the round written into the throwaway database, then the plugin turned on.
(cd "$CORE/server" && uv run python "$HERE/seed.py" "$GLUEOS_DB")
curl -fsS -X POST "$SERVER_URL/api/v1/plugins/days/enable" -H 'content-type: application/json' \
  -d '{"config": {}}' && echo enabled
sleep 4  # the worker runs on_enabled
