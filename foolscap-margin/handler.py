"""Deterministic half of the margin reader: pick what was written since the last run.

Zero model calls. The cursor lives in this plugin's own ``cursor`` record. The result lists ids and
titles only (never bodies); ``prompt.md`` reads those objects through the Glue tools.
"""

BATCH = 4  # objects per run, so one run fits the harness timeout; the rest wait for the next tick


def handle(ctx, trigger, payload):
    saved = ctx.query_records("cursor", limit=1)
    after = (saved[0].data["updated_at"], saved[0].data["object_id"]) if saved else None
    # With a cursor: the oldest BATCH rows after it (catch up). Without: the newest BATCH ("what
    # you wrote recently"). The cursor moves past plugin-written rows too, which are never read.
    rows = ctx.list_objects(after, limit=BATCH)
    if rows:  # at most once: the prompt half is not retried for these
        last = {"updated_at": rows[-1]["updated_at"], "object_id": rows[-1]["id"]}
        ctx.put_record("cursor", last, record_id=saved[0].id if saved else None)
    mine = [r for r in rows if not (r["created_by"] or "").startswith("plugin:")]
    return {"objects": [{"id": r["id"], "title": r["title"]} for r in mine]}
