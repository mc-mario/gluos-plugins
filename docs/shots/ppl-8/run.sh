#!/usr/bin/env bash
# The visual check of PPL.8: docs/shots/ppl-8/run.sh <core checkout> <out dir>
set -euo pipefail
export HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" CORE="$(realpath "$1")" OUT="$(realpath -m "$2")"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/ppl8.XXXXXX")"; trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/plugins" "$tmp/core-plugins" "$OUT"
cp -r "$HERE/../../../plugins/days" "$tmp/plugins/"
chmod -R o+rX "$tmp"
# GLUEOS_PLUGIN_FENCE=none: on a host whose checkout is under /root the fence's own user cannot reach
# the core's Python; the tests run unfenced too.
export GLUEOS_PLUGIN_FENCE=none GLUEOS_PLUGINS_DIR="$tmp/core-plugins" GLUEOS_USER_PLUGINS_DIR="$tmp/plugins" \
  GLUEOS_TIMEZONE=Europe/Madrid
cd "$CORE"
scripts/web-check.sh --worker --seed "$HERE/seed.sh" -- bash -c '
  node scripts/shoot.mjs --url "$APP_URL/#/" --out "$OUT" --name home --steps "$HERE/steps-full.json"
  node scripts/shoot.mjs --url "$APP_URL/#/" --out "$OUT" --name home --steps "$HERE/steps-home.json"
  node scripts/shoot.mjs --url "$APP_URL/#/" --out "$OUT" --name press --widths 1440 --themes light \
    --steps "$HERE/steps-press.json"
  (cd server && uv run python "$HERE/harness.py" "$GLUEOS_DB" "'"$tmp"'/plugins/days" "$OUT/harness.html")
  node scripts/shoot.mjs --url "file://$OUT/harness.html" --out "$OUT" --name widget --widths 1440 \
    --themes light --height 700 --steps "$HERE/steps-harness.json"'
for t in mes mes-dark; do
  node scripts/shoot.mjs --url "file://$CORE/docs/mockups/personal-plugins.html#$t" --out "$OUT" \
    --name "mock-$t" --widths 1440 --themes light --steps "$HERE/steps-mock.json"
done
