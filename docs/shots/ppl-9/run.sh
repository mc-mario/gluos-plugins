#!/usr/bin/env bash
# From the core checkout (needs scripts/web-check.sh, scripts/shoot.mjs and a headless Chromium):
#   docs/shots/ppl-9/run.sh <this repo> <out dir>
# The week is Mon 28 Dec 2026 to Sun 3 Jan 2027: run it on Thursday 31 December (the seed puts the
# one thing left to write at "now"); another day moves "today" and the days to come.
set -euo pipefail
repo=$(realpath "$1") out=$2 here=$(realpath "$(dirname "$0")")
export GLUEOS_PLUGINS_DIR=$repo/plugins GLUEOS_PLUGIN_FENCE=none GLUEOS_TIMEZONE=Europe/Madrid
shoot() { scripts/web-check.sh --seed "$here/seed.sh" -- node scripts/shoot.mjs --url '$APP_URL/#/p/weekly-review/week' --out "$out" "$@"; }
shoot --name screen --steps "$here/steps-week.json"                      # the week, 1440 and 390, light and dark
shoot --name press-nopage --widths 1440 --themes light --steps "$here/steps-press.json"   # Thu 31: Notes on that day
PPL9_PAGE=1 shoot --name press-page --widths 1440 --themes light --steps "$here/steps-press.json"  # with its page
node scripts/shoot.mjs --url "file://$PWD/docs/mockups/personal-plugins.html#mes" --out "$out/mock" --name mes --widths 1440 --themes light --steps "$here/steps-mock.json"
