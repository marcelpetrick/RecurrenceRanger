#!/usr/bin/env sh
# Single entry point for every code change: formatting, lint, static analysis,
# tests, a measured coverage report, the coverage gate and the version history.
set -eu
cd "$(dirname "$0")"

COVERAGE_MINIMUM=${COVERAGE_MINIMUM:-99}
COVERAGE_REPORT=${COVERAGE_REPORT:-coverage.json}

# PYTHON selects the interpreter, so the gate can be run on the current stable
# version as well, which is what hosted CI does.
if [ -z "${PYTHON:-}" ]; then
  if [ -x .venv/bin/python ]; then
    PYTHON=.venv/bin/python
  else
    PYTHON=python3
  fi
fi

echo "== pinned tools =="
"$PYTHON" scripts/tool_versions.py

echo "== formatting =="
"$PYTHON" -m ruff format --check src tests scripts

echo "== lint =="
"$PYTHON" -m ruff check src tests scripts

echo "== static analysis =="
"$PYTHON" -m mypy

echo "== tests and coverage =="
"$PYTHON" -m coverage erase
"$PYTHON" -m coverage run -m pytest -q
"$PYTHON" -m coverage report
"$PYTHON" -m coverage json -q -o "$COVERAGE_REPORT"

echo "== coverage gate =="
"$PYTHON" scripts/coverage_gate.py "$COVERAGE_REPORT" --minimum "$COVERAGE_MINIMUM"

echo "== version history =="
"$PYTHON" scripts/versioning.py check
