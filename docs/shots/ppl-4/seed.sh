# Sourced by the core's scripts/web-check.sh (it sees $SERVER_URL and $STUB_URL, and a queue worker runs beside the
# server): the plugin on with four repositories followed (one GitHub cannot answer for) and a note that links a fifth.
# PPL4_STATE=asked leaves the question in Now; PPL4_STATE=following answers Follow, which heads the note.
python3 - "$SERVER_URL" "$STUB_URL" "${PPL4_STATE:-asked}" <<'PY'
import json, sys, time, urllib.request

base, stub, state = sys.argv[1] + "/api/v1/", sys.argv[2], sys.argv[3]
ID = "github-releases"

def api(method, path, body=None):
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as res:
        return json.loads(res.read() or "null")

api("POST", "plugins/rescan")
api("POST", f"plugins/{ID}/enable", {"config": {"api_address": stub, "repositories": [
    "n8n-io/n8n", "anomalyco/opencode", "NousResearch/hermes-agent", "pingdotgg/t3code"]}})
api("POST", "actions", {"userAction": {"name": f"{ID}.refresh", "surfaceId": "core-glance", "context": {}}})
text = "Look at this: parametric CAD in Rust\n\nFor the bike rack. github.com/tangency-labs/solidcraft"
api("POST", "ingest", {"text": text, "kind": "note"})
for _ in range(60):  # the question is made by the queue's worker
    asked = [n for n in api("GET", "nodes?limit=50") if "Follow releases of" in json.dumps(n)]
    if asked:
        break
    time.sleep(0.5)
else:
    sys.exit("the question never came")
if state == "following":
    action = {"name": "answer", "surfaceId": "core-glance", "context": {"workNodeId": asked[0]["node_id"], "value": "follow"}}
    api("POST", "actions", {"userAction": action})
    time.sleep(2)
PY
