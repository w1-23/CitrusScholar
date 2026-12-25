#!/usr/bin/env bash
# Re-run all four research scenarios through the real Pi kernel.
# Writes one JSON per scenario into .runtime/acceptance/ and prints a summary.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PATH="$(dirname "$ROOT")/.toolchain/node/bin:$HOME/.local/bin:$PATH"
export CITRUS_USER="${CITRUS_USER:-demo}"
export CITRUS_PASS="${CITRUS_PASS:-$(cat .runtime/demo-password.txt)}"
export GATEWAY="${GATEWAY:-http://127.0.0.1:8083}"

pass=0
fail=0
for scenario in data-audit figure refs integrity; do
  echo "== $scenario"
  export CITRUS_DATA_DIR="/tmp/citrus-scenario-${scenario}"
  rm -rf "$CITRUS_DATA_DIR"
  if node tools/scenarios.mjs "$scenario"; then
    pass=$((pass + 1))
  else
    fail=$((fail + 1))
  fi
done

echo
echo "scenarios: ${pass} pass / ${fail} check"
echo "records: $(ls -1 .runtime/acceptance/scenario-*.json | wc -l)"
[[ $fail -eq 0 ]]
