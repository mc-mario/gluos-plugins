"""Deterministic half of the knowledge compiler: find the notes written since the last run.

Zero model calls. The cursor lives in this plugin's own ``cursor`` record. The result lists ids and
titles only (never bodies); ``prompt.md`` reads those objects through the Glue tools. When a button
press names its own ``object_ids`` (untrusted: deduplicated, id-shaped, at most BATCH) the cursor is
left alone and those are the sources (none valid: nothing to do, the cursor is not consulted).
"""

BATCH = 4  # sources per run, so one run fits the harness timeout; the rest wait for the next tick


def handle(ctx, trigger, payload):
    named = payload.get("object_ids")
    if isinstance(named, list) and named:
        ids = list(dict.fromkeys(i for i in named if isinstance(i, str) and 0 < len(i) <= 64))
        return {"objects": [{"id": i} for i in ids[:BATCH]]}
    saved = ctx.query_records("cursor", limit=1)
    after = (saved[0].data["updated_at"], saved[0].data["object_id"]) if saved else None
    # With a cursor: the oldest BATCH rows after it (catch up). Without: the newest BATCH.
    rows = ctx.list_objects(after, limit=BATCH)
    if rows:  # at most once: the prompt half is not retried for these
        last = {"updated_at": rows[-1]["updated_at"], "object_id": rows[-1]["id"]}
        ctx.put_record("cursor", last, record_id=saved[0].id if saved else None)
    mine = [r for r in rows if not (r["created_by"] or "").startswith("plugin:")]
    return {"objects": [{"id": r["id"], "title": r["title"]} for r in mine]}
