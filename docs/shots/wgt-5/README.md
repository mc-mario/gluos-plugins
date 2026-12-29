# WGT.5 · The daily game

The PNGs of the visual check are not committed. To take them again, with a checkout of the core at `core.lock`:

```sh
docs/shots/wgt-5/run.sh <core> <out dir>            # everything, about 8 minutes
docs/shots/wgt-5/run.sh <core> <out dir> '^sudoku'  # only the states whose name matches
```

It runs on the throwaway server of the core's `scripts/web-check.sh`: `seed.sh` turns the plugin on, and
`deal.py` deals one game and plays it so far. The look is the core's `docs/mockups/html-widget.html`:

```sh
node scripts/shoot.mjs --url "file://$PWD/docs/mockups/html-widget.html#nonogram,half,sheet,light" \
  --out <out dir>/mock --name half --widths 730 --height 950 --themes light
```

A name says game, state, level, where and theme:

| Shot | What it is |
|---|---|
| `<game>-<state>-<level>-card-1440-<theme>` | the home, the game used in its card |
| `…-card-page-288-1440-…`, `…-card-page-358-1440-…` | the plugin's page alone, that many pixels wide |
| `…-sheet-390-…` | a phone, the card pressed: the game large in the sheet |

The nonograms are the largest board of each level (*A star*, *A beetle*, *The Earth*), and *A dumbbell* the
widest of the easy ones.

## Played for real

```sh
docs/shots/wgt-5/drive.sh <core>
```

`drive.mjs` solves the day's nonogram with a mouse (and marks and clears with the other button and the
keyboard), while a second page, a phone, follows; reloads; changes the level and draws with a finger in the
phone's sheet; changes to a sudoku and solves it by its keys and the keyboard; changes back, and finds the
first game solved; then runs the cron a minute before midnight and at midnight: another drawing, and
what was played is deleted. It fails on an error in the app's page or in a frame.
