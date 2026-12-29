#!/usr/bin/env bash
# Plays a nonogram and a sudoku in Chromium, on a throwaway server: README.md says what is checked.
#
#   docs/shots/wgt-5/drive.sh <a checkout of mc-mario/gluos>
set -euo pipefail
export HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export GLUEOS_TIMEZONE=Europe/Madrid GLUEOS_PLUGINS_DIR="$HERE/../../../plugins" PYTHONDONTWRITEBYTECODE=1
cd "${1:?usage: drive.sh <core>}"
scripts/web-check.sh --worker --seed "$HERE/seed.sh" -- bash -c 'node "$HERE/drive.mjs" "$APP_URL" "$SERVER_URL"'
