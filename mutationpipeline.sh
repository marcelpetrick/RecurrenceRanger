#!/usr/bin/env sh
# Mutation testing of src and scripts with the gate that hosted CI applies as well.
# It takes minutes rather than seconds, so it is separate from localpipeline.sh.
set -eu
cd "$(dirname "$0")"

MUTATION_MINIMUM=${MUTATION_MINIMUM:-80}

if [ -z "${PYTHON:-}" ]; then
  if [ -x .venv/bin/python ]; then
    PYTHON=.venv/bin/python
  else
    PYTHON=python3
  fi
fi

echo "== mutation testing =="
rm -rf mutants
"$PYTHON" -m mutmut run
"$PYTHON" -m mutmut export-cicd-stats

echo "== mutation gate =="
"$PYTHON" scripts/mutation_gate.py mutants/mutmut-cicd-stats.json --minimum "$MUTATION_MINIMUM"
