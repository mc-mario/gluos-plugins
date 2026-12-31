"""The widget alone, as the widget try frames it (288 and 358, light and dark), on the card's
ground, with the data a run published: python harness.py <db> <plugin folder> <out.html>."""

import json
import sys
from pathlib import Path

from glueos import db
from glueos.plugins import widget_try, widgets

conn = db.connect(sys.argv[1])
data = json.loads(
    conn.execute(
        "select json(a2ui_data) from surfaces where surface_id='plugin:days:month'"
    ).fetchone()[0]
)["days"]
folder = Path(sys.argv[2])
manifest = json.loads((folder / "plugin.json").read_text())
page = widgets.document(folder, manifest, "month")
tokens = widget_try._tokens()
frames = [[288, "light"], [358, "light"], [288, "dark"], [358, "dark"]]
CARD = (
    "const card = document.createElement('div');"
    " card.style.cssText = `padding:16px;margin:12px;border-radius:12px;"
    "background:${tokens[theme]['--mu-surface']};border:1px solid ${tokens[theme]['--mu-line']}`;"
    " card.append(frame); document.body.append(card);"
)
start = widget_try.START.replace("document.body.append(frame);", CARD)
given = ", ".join(json.dumps(v).replace("</", "<\\/") for v in (page, data, False, frames, tokens))
Path(sys.argv[3]).write_text(
    widget_try.HOST.replace(
        "align-items:start", "align-items:start;flex-wrap:wrap;background:#8a8a8a"
    )
    + f"<script>{start}({given})</script>"
)
Path(sys.argv[3] + ".json").write_text(json.dumps(data))
