"""Home chores: the worked example of a plugin that brings a field and a list (LST.11).

The ``room`` field and the "Around the house" list are declared in ``plugin.json`` and made by the
core when the plugin is enabled; this handler only has the one command, ``add-chore``, which makes
a note to fill in (set its Room and the note joins the list). No model calls.
"""


def handle(ctx, trigger, payload):
    note = ctx.create_object("note", title="A chore to do")
    return {"open": note["id"]}
