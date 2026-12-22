"""Fail unless line and branch coverage each reach the required minimum."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def measured(report: dict) -> dict[str, tuple[int, int]]:
    """Return the covered and total counts of lines and branches.

    The two are kept apart, because a combined percentage hides poor branch coverage behind
    the much larger number of lines.
    """
    totals = report["totals"]
    return {
        "line": (int(totals["covered_lines"]), int(totals["num_statements"])),
        "branch": (int(totals["covered_branches"]), int(totals["num_branches"])),
    }


def percent(covered: int, total: int) -> float:
    if total < 1:
        raise ValueError("nothing was measured")
    return 100 * covered / total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coverage-gate", description=__doc__)
    parser.add_argument("report", type=Path, help="coverage JSON report")
    parser.add_argument("--minimum", type=float, default=99.0)
    args = parser.parse_args(argv)
    try:
        counts = measured(json.loads(args.report.read_text(encoding="utf-8")))
        reached = {kind: percent(*count) for kind, count in counts.items()}
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"coverage-gate: unusable report {args.report}: {error}", file=sys.stderr)
        return 1
    failed = False
    for kind, (covered, total) in counts.items():
        summary = f"coverage-gate: {kind} coverage {reached[kind]:.2f}% ({covered} of {total})"
        if reached[kind] < args.minimum:
            failed = True
            print(f"{summary}, below {args.minimum:.2f}%", file=sys.stderr)
        else:
            print(f"{summary}, at least {args.minimum:.2f}%")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
