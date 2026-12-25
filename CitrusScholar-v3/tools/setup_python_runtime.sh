#!/usr/bin/env bash
# Create the per-install research Python runtime used by Pi's shell tools.
# Requires uv (https://docs.astral.sh/uv/) or falls back to python3 -m venv.
set -euo pipefail

DATA="${1:-$HOME/CitrusScholarData}"
TARGET="$DATA/python"
PY="${CITRUS_BASE_PYTHON:-python3}"

mkdir -p "$DATA"
if [[ -x "$TARGET/bin/python" ]]; then
  echo "runtime already exists: $TARGET"
else
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$PY" "$TARGET"
    uv pip install --python "$TARGET/bin/python" \
      numpy pandas scipy statsmodels matplotlib openpyxl pandera duckdb frictionless
  else
    "$PY" -m venv "$TARGET"
    "$TARGET/bin/python" -m pip install --upgrade pip
    "$TARGET/bin/python" -m pip install \
      numpy pandas scipy statsmodels matplotlib openpyxl pandera duckdb frictionless
  fi
fi

"$TARGET/bin/python" - <<'PY'
import numpy, pandas, scipy, statsmodels, matplotlib, openpyxl, pandera, duckdb, frictionless
print("research runtime ok:", numpy.__version__, pandas.__version__, pandera.__version__, duckdb.__version__)
PY
echo "Add $TARGET/bin to PATH or restart the desktop app; it prefers this runtime."
