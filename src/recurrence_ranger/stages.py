"""What the commands of the analysis stages have in common."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path

from recurrence_ranger import localmodel


def report_outcome(prog: str, stage: Callable[[], dict]) -> int:
    """Run a stage and print its summary, or a one-line error with exit code 1."""
    try:
        summary = stage()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"{prog}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


def outdated(version_column: str, version: int) -> str:
    """Return the SQL condition that finds the model decisions of another version.

    They answer another question than the one asked now, so they are open again. A decision
    made by an exact rule or by hand does not depend on what the model was sent.
    """
    return f"({version_column}!={version} AND model NOT IN ('deterministic','manual'))"


def corpus_parser(prog: str, description: str | None) -> argparse.ArgumentParser:
    """Return the parser of a stage that works on one derived corpus."""
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("corpus", type=Path, help="private derived SQLite database")
    return parser


def add_model_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", default=localmodel.DEFAULT_MODEL)
    parser.add_argument(
        "--endpoint",
        default=localmodel.DEFAULT_ENDPOINT,
        help="local Ollama generate endpoint; must start with http://127.0.0.1:",
    )
    parser.add_argument("--batch-size", type=int, default=localmodel.DEFAULT_BATCH_SIZE)
    parser.add_argument(
        "--concurrency",
        type=int,
        default=localmodel.DEFAULT_CONCURRENCY,
        help="requests answered at once by the local model",
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="stop after this many prompts; 0 means no limit"
    )


def model_options(args: argparse.Namespace) -> dict:
    """Return the parsed model options as the keyword arguments of a model stage."""
    return {
        "model": args.model,
        "endpoint": args.endpoint,
        "batch_size": args.batch_size,
        "concurrency": args.concurrency,
        "limit": args.limit,
    }
