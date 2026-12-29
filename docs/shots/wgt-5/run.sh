#!/usr/bin/env bash
# The shots of WGT.5: README.md says what each one is.
#
#   docs/shots/wgt-5/run.sh <a checkout of mc-mario/gluos> <out dir> [only the states whose name matches this]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run.sh <core> <out dir> [states]}" && pwd)"
OUT="$(mkdir -p "${2:?usage: run.sh <core> <out dir> [states]}" && cd "$2" && pwd)"
export HERE="$here" OUT ONLY="${3:-.}" GLUEOS_TIMEZONE=Europe/Madrid GLUEOS_PLUGINS_DIR="$here/../../../plugins"
export PYTHONDONTWRITEBYTECODE=1
cd "$core"
scripts/web-check.sh --worker --seed "$here/seed.sh" -- bash -c '
  set -euo pipefail
  shoot() { # name, then what deal.py takes
    [[ $1 =~ $ONLY ]] || return 0
    server/.venv/bin/python -W ignore "$HERE/deal.py" "${@:2}"
    node scripts/shoot.mjs --url "\$APP_URL/#/" --out "$OUT" --name "$1-card" --steps "$HERE/steps-card.json" --widths 1440
    node scripts/shoot.mjs --url "\$APP_URL/#/" --out "$OUT" --name "$1-sheet" --steps "$HERE/steps-sheet.json" --widths 390
  }
  for state in empty half done; do
    shoot "nonogram-$state-easy" nonogram easy $state "A star"
    shoot "nonogram-$state-medium" nonogram medium $state "A beetle"
    shoot "nonogram-$state-hard" nonogram hard $state "The Earth"
    shoot "sudoku-$state-medium" sudoku medium $state 2026-12-29
  done
  shoot nonogram-half-easy-widest nonogram easy half "A dumbbell"
  shoot sudoku-empty-easy sudoku easy empty 2026-12-29
  shoot sudoku-empty-hard sudoku hard empty 2026-12-29
'
