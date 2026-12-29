# Sourced by the core's scripts/web-check.sh ($SERVER_URL): a home around the game, as the mock has it.
for text in "Ideas for the balcony" "Lentils with chorizo"; do
  curl -fsS -X POST -H 'content-type: application/json' "$SERVER_URL/api/v1/objects" \
    -d "{\"kind\": \"note\", \"blocks\": {\"version\": 1, \"blocks\": [{\"id\": \"b1\", \"type\": \"markdown\", \"text\": \"$text\"}]}}" >/dev/null
done
curl -fsS -X POST -H 'content-type: application/json' "$SERVER_URL/api/v1/plugins/daily-game/enable" -d '{}' >/dev/null
# Turned on, it deals today's game by itself, in the worker: deal.py waits for it.
for _ in $(seq 1 100); do
  curl -fsS "$SERVER_URL/api/v1/surfaces" | grep -q plugin:daily-game:glance && break
  sleep 0.1
done
