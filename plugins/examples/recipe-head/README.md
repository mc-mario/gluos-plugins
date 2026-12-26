# Recipe head

An example of the head of a note: the one card a plugin may put at the top of a note's details
(slot `object.head`, `docs/EXTENDING.md` §6, *A card at the head of a note*).

A note that says how many it serves and how long it takes, such as *Lentil soup. Serves 4, 45 min*,
gets the card *Recipe · Serves 4 · 45 min*. It shows:

- **The id and the target**: `plugin:recipe-head:object.head:<note id>`, with the note as
  `target_object_id`.
- **Kept live**: every save of the note (`on_object_saved`) draws the card again from what the note
  says now.
- **Taken down**: a note that no longer says both loses its card (`remove_surface`).
- **The first keeps it**: when another plugin's card already heads the note, publishing raises
  `ctx.HeadTaken`; the plugin leaves that card alone and logs it.

It reads nothing outside the note and calls no model. Its tests are
`server/tests/test_recipe_head_plg70.py`.
