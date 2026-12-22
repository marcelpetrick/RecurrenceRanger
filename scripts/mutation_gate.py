"""Fail unless enough mutants were killed by a failing test."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def measured(stats: dict) -> tuple[int, int]:
    """Return the killed and total number of mutants from mutmut's exported statistics.

    Only a failing test counts as a kill. A timeout, a crash and a mutant that no test
    reaches count against the score, and so does one that was never run.
    """
    if int(stats["check_was_interrupted_by_user"]):
        raise ValueError("the mutation run was interrupted")
    return int(stats["killed"]), int(stats["total"])


def outcomes(stats: dict) -> str:
    """List what happened to the mutants that were not killed."""
    kinds = ("survived", "timeout", "no_tests", "suspicious", "segfault", "skipped")
    return ", ".join(f"{int(stats.get(kind, 0))} {kind.replace('_', ' ')}" for kind in kinds)


def percent(killed: int, total: int) -> float:
    if total < 1:
        raise ValueError("no mutant was generated")
    return 100 * killed / total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mutation-gate", description=__doc__)
    parser.add_argument("stats", type=Path, help="JSON written by mutmut export-cicd-stats")
    parser.add_argument("--minimum", type=float, default=80.0)
    args = parser.parse_args(argv)
    try:
        stats = json.loads(args.stats.read_text(encoding="utf-8"))
        killed, total = measured(stats)
        others = outcomes(stats)
        score = percent(killed, total)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"mutation-gate: unusable statistics {args.stats}: {error}", file=sys.stderr)
        return 1
    summary = f"mutation-gate: mutation score {score:.2f}% ({killed} of {total} mutants killed)"
    print(f"mutation-gate: not killed: {others}")
    if score < args.minimum:
        print(f"{summary}, below {args.minimum:.2f}%", file=sys.stderr)
        return 1
    print(f"{summary}, at least {args.minimum:.2f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
