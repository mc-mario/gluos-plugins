"""Recipe head: the smallest plugin that fills the head of a note (slot ``object.head``, PLG.70).

A note that says how many it serves (*Serves 4*) and how long it takes (*45 min*) gets one card at
the top of its details. Every save draws it again from what the note says now, and a note that no
longer says both loses it. The first plugin to publish a note's head keeps the place: one another
plugin holds is left alone, and logged. No network, no model.
"""

import logging
import re

from glueos.domain.surfaces import HeadTaken

ID = "recipe-head"
SERVES = re.compile(r"\bserves\s+(\d{1,3})\b", re.IGNORECASE)
TAKES = re.compile(r"\b(\d{1,4})\s*min(?:utes)?\b", re.IGNORECASE)
log = logging.getLogger(f"glueos.plugins.{ID}")


def handle(ctx, trigger, payload):
    note = ctx.get_object(payload["object_id"])
    if note is None:
        return None
    head_id = f"plugin:{ID}:object.head:{note['id']}"
    said = _text(note)
    serves, takes = SERVES.search(said), TAKES.search(said)
    if serves is None or takes is None:
        ctx.remove_surface(head_id)
        return {"done": "Not a recipe"}
    try:
        ctx.publish_surface("object.head", _card(serves[1], takes[1]), surface_id=head_id,
                            target_object_id=note["id"])  # fmt: skip
    except HeadTaken as taken:
        log.info("left the head of a note alone: %s", taken)
        return {"done": "Another plugin's card heads this note"}
    return {"done": f"Serves {serves[1]} · {takes[1]} min"}


def _text(note):
    blocks = (note.get("blocks") or {}).get("blocks") or []
    return "\n".join([note.get("title") or "", *(b["text"] for b in blocks
                                                  if isinstance(b.get("text"), str))])  # fmt: skip


def _card(serves, takes):
    return [
        {"id": "root", "component": "Row", "children": ["sign", "words"], "gap": "medium",
         "align": "center"},
        {"id": "sign", "component": "Icon", "name": "utensils"},
        {"id": "words", "component": "Column", "children": ["title", "about"], "gap": "tight"},
        {"id": "title", "component": "Text", "variant": "title", "text": "Recipe"},
        {"id": "about", "component": "Text", "variant": "caption",
         "text": f"Serves {serves} · {takes} min"},
    ]  # fmt: skip
