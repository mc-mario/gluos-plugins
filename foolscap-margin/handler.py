"""Deterministic half of the margin reader: pick what was written since the last run.

Zero model calls. The cursor lives in this plugin's own ``cursor`` record, which the handler only
*proposes* to move (``commit``): the runtime writes it once the prompt half succeeded, and only if
no other run moved it meanwhile, so a failed or skipped run is retried on the same batch and two
runs never fork the cursor. The result lists ids and titles only (never bodies); ``prompt.md``
reads those objects through the Glue tools. Nothing new, or only this plugin's own pages: no model
run at all.
"""

BATCH = 4  # objects per run, so one run fits the harness timeout; the rest wait for the next tick


def handle(ctx, trigger, payload):
    saved = ctx.query_records("cursor", limit=1)
    after = (saved[0].data["updated_at"], saved[0].data["object_id"]) if saved else None
    # With a cursor: the oldest BATCH rows after it (catch up). Without: the newest BATCH ("what
    # you wrote recently"). The cursor moves past plugin-written rows too, which are never read.
    rows = ctx.list_objects(after, limit=BATCH)
    if not rows:
        return None
    last = {"updated_at": rows[-1]["updated_at"], "object_id": rows[-1]["id"]}
    move = {
        "collection": "cursor",
        "record_id": saved[0].id if saved else f"{ctx.plugin_id}:cursor",  # one cursor, upserted
        "data": last,
        "expect": saved[0].data if saved else None,  # refused if another run moved it first
    }
    mine = [r for r in rows if not (r["created_by"] or "").startswith("plugin:")]
    if not mine:  # only the cursor moves: the runtime commits it, no model run
        return {"commit": [move]}
    return {"commit": [move], "objects": [{"id": r["id"], "title": r["title"]} for r in mine]}
