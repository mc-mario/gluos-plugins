"""Projects: *New project*, the one thing the plugin does by code. No model calls.

The fields (Project, Goes here), the lists (Projects, Unsorted, Project notes) and the question
(Which project is this for?) are in ``plugin.json``: the core makes them when the plugin is turned
on, and the plugin holds no table and no record of its own. ``new-project`` takes the words typed
in the Command Bar (``takes_text``) as the project's name and makes a note tagged ``project`` in
its Tags, with an empty line to write in, an empty *Goes here* and, placed *With this note* by
*Project*, the space's To do (when it has one) and a list of the project's notes. It answers
``{"open": <note id>}``, so the bar opens the note to write in. It reads no note's text: it writes
one.
"""

NAME_MAX = 120
UNNAMED = "New project"
TAG = "project"  # in the note's Tags, never in its words
FIELD = "Project"
GOES_HERE = "Goes here"


def handle(ctx, trigger, payload):
    found = ctx.lists()
    here = [
        ("todo", found["core"].get("todo")),  # the space's To do, once it has one
        ("notes", found["own"].get("project-notes")),
    ]
    blocks = [{"id": "intro", "type": "markdown", "text": ""}]
    for block_id, list_id in here:
        if list_id is not None:
            blocks.append(
                {
                    "id": block_id,
                    "type": "list_view",
                    "listId": list_id,
                    "withThisNote": True,
                    "field": FIELD,
                }
            )
    note = ctx.create_object(
        "note",
        title=name_of(payload),
        blocks={"version": 1, "blocks": blocks},
        fields={"Tags": [TAG], GOES_HERE: ""},
    )
    return {"open": note["id"]}


def name_of(payload):
    """The project's name: the typed words on one line, at most ``NAME_MAX`` characters (the press
    comes from the client, so anything else is no name); without words, ``UNNAMED``."""
    text = payload.get("text") if isinstance(payload, dict) else None
    words = " ".join(text.split()) if isinstance(text, str) else ""
    return words[:NAME_MAX].rstrip() or UNNAMED
