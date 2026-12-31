#!/usr/bin/env bash
# Seeds a throwaway server for the markets plugin's visual check; sourced by scripts/web-check.sh
# (it sees $SERVER_URL) with $STUB_URL set to docs/shots/ppl-5/stub.py's address. Two rounds: every
# value as of the day before yesterday, then yesterday's with Inditex not answering, so its row is old.
set -euo pipefail
api=$SERVER_URL/api/v1
post() {
  local code
  code=$(curl -sS -o /dev/stderr -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d "$2" "$api/$1")
  echo " POST $1 -> $code" >&2
  [[ $code == 2* ]]
}
config=$(cat <<J
{"config": {"number_format": "1.234,56", "currency_position": "after the price", "source_url": "$STUB_URL",
 "values": [
  {"symbol": "0P0001CLDK.F", "name": "Fidelity MSCI World"},
  {"symbol": "^GSPC", "name": "S&P 500"},
  {"symbol": "SAN.MC", "name": "Santander"},
  {"symbol": "ITX.MC", "name": "Inditex"},
  {"symbol": "BTC-EUR", "name": "Bitcoin"}]}}
J
)
refresh='{"userAction": {"name": "markets.refresh", "surfaceId": "core-glance", "context": {}}}'
post plugins/markets/enable "$config"
curl -fsS "$STUB_URL/__asof/1" >/dev/null
post actions "$refresh"
curl -fsS "$STUB_URL/__asof/0" >/dev/null
curl -fsS "$STUB_URL/__fail/ITX.MC" >/dev/null
post actions "$refresh" || true  # the run fails after publishing: Inditex did not answer
