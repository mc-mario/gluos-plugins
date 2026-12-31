# PPL.3 shots: Feeds, a source may show its rows with a large picture and two lines (mc-mario/gluos#3138)

`stub.py` serves three small feeds (Polygon, RSS with `media:content`; Rock Paper Shotgun, Atom with an image
enclosure and one entry with no picture; a selfhosted blog, RSS with `media:thumbnail`). `seed.sh` turns Feeds on in a
throwaway server with those and the live Hacker News front page as its four tabs, Polygon and Rock Paper Shotgun with
the new switch on, Hacker News with the field set (it must be ignored) and the blog with it off, and puts the card in the
middle column of Home. The plugin only takes `https` pictures and the stub is plain http, so the pictures are named
`https://pics.stub.test/<name>.svg` and `steps-home.json` swaps them for gradients in the page it shoots; nothing else
about the page is touched. `steps-home.json` measures each row of the tab (its picture, its height, the lines of its
summary) and shoots each tab; `steps-settings.json` shoots the plugin's settings page and the Sources list with two rows
open.

```sh
docs/shots/ppl-3/run.sh <core checkout> /tmp/ppl3          # home and settings, 1440 and 390, light and dark
docs/shots/ppl-3/run.sh <core checkout> /tmp/ppl3 home     # or one of them
M="file://<core checkout>/docs/mockups/personal-plugins.html"
for s in escritorio feeds escritorio-dark feeds-dark; do
  node <core checkout>/scripts/shoot.mjs --url "$M#$s" --out /tmp/ppl3/mock --name "$s" --widths 1440 --themes light --height 1000
done
```

`run.sh` runs unfenced (`GLUEOS_PLUGIN_FENCE=none`): on a host running as root with no sandbox, the uid fence cannot pass the
temporary folders. The core needs the plugin API of PPL.1 (1.5.0). The images stay out of the tests; three are committed.
