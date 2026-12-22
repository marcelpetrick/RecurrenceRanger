"""Write the measured coverage and mutation score as badge data for shields.io."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import coverage_gate
import mutation_gate


def endpoint(label: str, percent: float, minimum: float) -> dict[str, object]:
    """Describe one badge in the format of the shields.io endpoint.

    The figure is rounded down, so a badge never shows a value that was not reached.
    """
    return {
        "schemaVersion": 1,
        "label": label,
        "message": f"{math.floor(percent * 10) / 10:.1f}%",
        "color": "brightgreen" if percent >= minimum else "red",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="badges", description=__doc__)
    parser.add_argument("coverage", type=Path, help="coverage JSON report")
    parser.add_argument("mutation", type=Path, help="JSON written by mutmut export-cicd-stats")
    parser.add_argument("output", type=Path, help="directory for the badge files")
    args = parser.parse_args(argv)
    counts = coverage_gate.measured(json.loads(args.coverage.read_text(encoding="utf-8")))
    killed = mutation_gate.measured(json.loads(args.mutation.read_text(encoding="utf-8")))
    badges = {
        "line-coverage": endpoint("line coverage", coverage_gate.percent(*counts["line"]), 99),
        "branch-coverage": endpoint(
            "branch coverage", coverage_gate.percent(*counts["branch"]), 99
        ),
        "mutation-score": endpoint("mutation score", mutation_gate.percent(*killed), 80),
    }
    args.output.mkdir(parents=True, exist_ok=True)
    for name, badge in badges.items():
        (args.output / f"{name}.json").write_text(json.dumps(badge) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
