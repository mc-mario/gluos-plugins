# Daily game

A game on Home: a nonogram that turns out to be a small drawing, or a sudoku. Solving it shows
the drawing and its name, and nothing else: no streak, no count, no time. It calls no service and no
model, and needs no setup.

## The settings

- **Game**: *nonogram* (as it comes) or *sudoku*.
- **Level**: *easy* (as it comes), *medium* or *hard*.

A setting changed shows within five minutes, or at once with *Run now* on the plugin's page: it starts the
game of that choice for today. Each game and level keeps its own board apart, so changing back the same day
finds what you had done.

## The game

The game you are playing stays on Home, also when the day turns, until you solve it or start another. **Start
another**, under the board, asks once and then replaces the game with another of the same game and level; the
saved board of the game it replaces is deleted.

**A solved game leaves Home 15 minutes after you solve it.** The next one comes at midnight where you are (the
time zone Gluos has for you), or before that if you press *Start another*. If the server was off then, it comes
within five minutes of being back.

A game's puzzle comes from its day, its level and how many times you have pressed *Start another*, so it is the
same on every device. A level's drawings go round in one order: none comes back before you have seen the others
(68 easy, 80 medium and 44 hard). An update that changes the set changes the order too, and one can come back
sooner then.

**What you played is deleted when a new game starts.** Only the boards of its day are kept, so nothing piles up.

## How to play

A nonogram's numbers say how long each run of filled squares is in that row or column, in order. Press or draw
along a row or a column to fill; *Mark empty*, or the other mouse button, puts a dot where nothing goes. A
line's numbers dim once they are right. With the keyboard: the arrows, *Home* and *End* move, *Space* does what
the chosen tool does and *x* marks empty.

In a sudoku, press a square and then a digit, or type it; *Backspace* clears it. *Annotate* (or *a*) switches the
keys to pencil marks: a digit pressed is added to the square as a small note, or taken away, and *Clear* empties
the square. A digit that is twice in its row, column or box shows in red, and a pencil note that duplicates a
digit placed in its row, column or box shows in red too.

On a phone the card is a still picture: press it and the game opens large in a sheet. On a desktop the large
view centers the game comfortably instead of stretching it across the window, and *Smaller* and *Larger* zoom
the board from 100% to 150%; the chosen zoom is kept with the board.

## The levels

Every game has one solution and none needs a guess.

| | Nonogram | Sudoku |
|---|---|---|
| easy | two rounds at most, 170 squares at most | a digit has one place left in a row, column or box |
| medium | three or four rounds, or a larger board | also: a square has one digit left |
| hard | five rounds or more | also: pairs, and a digit kept to one line of a box |

A round is every row and then every column, each settled as far as its own numbers go. A sudoku is of a level
when the logic of the level below does not finish it.

## The drawings

They are from **[1-bit Pixel Icons](https://nikoichu.itch.io/pixel-icons) by Nikoichu**, marked
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). Thank you. They were chosen by hand from those
with one solution: things, animals and food, no logos and no two alike. The names and the colours are ours.

The repo's `scripts/daily_game_drawings.txt` is the choice, one line a drawing, and
`scripts/daily_game_drawings.py` builds `drawings.json` from it and the archive of that page:

```
uv run scripts/daily_game_drawings.py <pixel icons zip>                    # writes drawings.json
uv run scripts/daily_game_drawings.py <pixel icons zip> --check            # says whether it is what this builds
uv run scripts/daily_game_drawings.py <pixel icons zip> --sheet sheet.png  # all of them, to look at
```
