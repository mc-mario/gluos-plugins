# Sourced by the core's scripts/web-check.sh (it sees $SERVER_URL and $server_tmp): two spaces with the Journal on.
# "Personal" has nothing set up and two journal notes of before 1.0.0; "Garden" has measures and a month of pages.
python3 - "$SERVER_URL" "$server_tmp/glueos.db" <<'PY'
import json, sqlite3, sys, urllib.request
from datetime import date, datetime, timedelta, timezone

base, db = sys.argv[1] + "/api/v1/", sys.argv[2]
today = date.today()
PID, LINE = "daily-prompt", "The day in one line"

def api(method, path, body=None):
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as res:
        return json.loads(res.read() or "null")

ago = lambda n: today - timedelta(days=n)
words = lambda *texts: {"version": 1, "blocks": [{"id": f"w{i}", "type": "markdown", "text": t} for i, t in enumerate(texts)]}
conn = sqlite3.connect(db, timeout=10)

def note(space, on, at, title, *texts, by="human", props=None):
    row = api("POST", "objects", {"kind": "note", "title": title, "blocks": words(*texts), "space": space, "props": props or {}})
    h, m = map(int, at.split(":"))
    stamp = datetime(on.year, on.month, on.day, h, m).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    conn.execute("UPDATE objects SET created_at = ?, updated_at = ?, created_by = ? WHERE id = ?", (stamp, stamp, by, row["id"]))
    conn.commit()
    return row["id"]

home = api("GET", "spaces")[0]["id"]
api("PATCH", f"spaces/{home}", {"name": "Personal"})
garden = api("POST", "spaces", {"name": "Garden", "colour": "3"})["id"]

# --- Personal: the days as 0.5.1 left them, then the update turned on ---
for back, answer in ((3, "The bakery was shut, so we walked on to the canal."), (9, "How early it gets dark now.")):
    on = ago(back)
    linked = note(home, on, "11:20", "Shelves for the hall" if back == 3 else "Train times", "Measure the wall first.")
    old = note(home, on, "20:31", f"{on:%A} {on.day} {on:%B} {on.year}",
               f"## What was different about today?\n\n{answer}",
               f"## Also that day\n\n- [{'Shelves for the hall' if back == 3 else 'Train times'}](#/o/{linked})",
               by=f"plugin:{PID}", props={"Tags": ["journal"]})
    conn.execute("INSERT INTO plugin_records (id, plugin_id, space_id, collection, data, updated_at) VALUES (?, ?, ?, 'days', jsonb(?), ?)",
                 (f"old-{back}", PID, home, json.dumps({"day": on.isoformat(), "note_id": old, "links": {"id": "w1", "text": "", "skip": []}}), "2026-01-01T00:00:00.000Z"))
    conn.commit()
note(home, today, "00:10", "Ideas for the talk", "Start with the map.")
api("POST", f"plugins/{PID}/enable?space={home}", {"config": {"prepare": False}})
# there is no worker here, so the first press is what keeps the old notes
api("POST", "actions", {"userAction": {"name": f"{PID}.ask", "surfaceId": "core-glance", "spaceId": home, "context": {}}})

# --- Garden: measures, and a month of pages ---
MEASURES = [{"name": "Watered", "kind": "tick"}, {"name": "Greenhouse open", "kind": "tick"},
            {"name": "Weather", "kind": "choice", "options": "Sun, Cloud, Rain"},
            {"name": "Lowest °C", "kind": "number", "line": True}, {"name": "Picked", "kind": "text"}]
api("POST", f"plugins/{PID}/enable?space={garden}", {"config": {"prepare": False, "measures": MEASURES}})
SAID = ["The first frost got the last tomatoes.", "Turned the compost.", "", "Fog until noon.", "Planted garlic.", "", "The robin is back."]
for back in range(0, 25):
    if back in (6, 7, 8, 9, 13):
        continue
    fields = {"Weather": ("Sun", "Cloud", "Rain")[back * 5 % 3], "Lowest °C": 4 - back * 7 % 9}
    if SAID[back % 7]: fields[LINE] = SAID[back % 7]
    if back % 3 == 0: fields["Watered"] = True
    if back % 4 == 1: fields["Greenhouse open"] = True
    if back % 6 == 0: fields["Picked"] = "Leeks"
    body = {"space": garden, "fields": fields}
    if back % 5 == 0: body["blocks"] = words("Covered the beds before it got dark. The leeks can wait another week.")
    api("POST", f"days/{ago(back)}/page", body)
note(garden, today, "00:15", "Seeds to order", "Broad beans, two kinds of lettuce.")
PY
