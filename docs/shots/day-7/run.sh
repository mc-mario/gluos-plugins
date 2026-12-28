#!/usr/bin/env bash
# The visual check of DAY.7, with the core's scripts: README.md says what each shot is.
#
#   docs/shots/day-7/run.sh <core checkout> <out dir> [home|garden|settings]
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
core="$(cd "${1:?usage: run.sh <core checkout> <out dir> [home|garden|settings]}" && pwd)"
out="$(mkdir -p "${2:?usage: run.sh <core checkout> <out dir>}" && cd "$2" && pwd)"
export GLUEOS_TIMEZONE=Europe/Madrid GLUEOS_PLUGINS_DIR="$here/../../../plugins"
for part in ${3:-home garden settings}; do
  height=1000
  [[ $part == settings ]] && height=1900
  "$core/scripts/web-check.sh" --seed "$here/seed.sh" -- node "$core/scripts/shoot.mjs" \
    --url '$APP_URL/#/' --out "$out" --name "$part" --height "$height" --steps "$here/steps-$part.json"
done
