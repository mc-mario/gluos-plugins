"""Deterministic half of the margin reader: pick what was written since the last run.

Zero model calls. The cursor lives in this plugin's own ``cursor`` record. The result lists ids and
titles only (never bodies); ``prompt.md`` reads those objects through the Glue tools.
"""

from glueos.domain import objects
from glueos.mcp_tools import CapabilityDenied

BATCH = 20  # objects per run; the rest wait for the next tick
PAGE = 200


def handle(ctx, trigger, payload):
    # PluginContext has no object reader, so this uses its connection; the capability check stays.
    if "objects:read" not in ctx.capabilities:
        raise CapabilityDenied("plugin 'foolscap-margin' lacks capability 'objects:read'")
    saved = ctx.query_records("cursor", limit=1)
    since = saved[0].data["updated_at"] if saved else ""
    fresh, before = [], None
    while True:  # newest first, until we reach what the last run already covered
        page = objects.list_objects(ctx._conn, before=before, limit=PAGE)
        fresh += [
            o for o in page if o.updated_at > since and not o.created_by.startswith("plugin:")
        ]
        if len(page) < PAGE or page[-1].updated_at <= since:
            break
        before = objects.cursor(page[-1])
    batch = sorted(fresh, key=lambda o: (o.updated_at, o.id))[:BATCH]  # oldest first: catch up
    if batch:  # at most once: the prompt half is not retried for these
        record_id = saved[0].id if saved else None
        ctx.put_record("cursor", {"updated_at": batch[-1].updated_at}, record_id=record_id)
    return {"objects": [{"id": o.id, "title": o.title} for o in batch]}
