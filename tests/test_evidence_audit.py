import json
import re
import sqlite3

import pytest

from recurrence_ranger.evidence_audit import PATTERNS, audit, main


def test_audit_counts_distinct_sources_and_excludes_planning_prompts(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE prompts (
                 primary_record_id INTEGER, profile TEXT, session TEXT,
                 project TEXT, text TEXT, authorship TEXT)"""
        )
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,?,?,?,?)",
            [
                (4, "claude", "one", "/a", "Use atomic commits and GitHub Actions.", "human"),
                (8, "claude", "one", "/a", "Use atomic commits.", "human"),
                (12, "codex", "two", "/b", "Use atomic commits.", "human"),
                (15, "codex", "three", "/RecurrenceRanger", "Use atomic commits.", "human"),
                (
                    20,
                    "codex",
                    "four",
                    "/20260921_MarcelsWishlistForSoftwareProjects",
                    "Use atomic commits.",
                    "human",
                ),
                (23, "claude", "five", "/c", "Use atomic commits.", "uncertain"),
                (
                    30,
                    "codex",
                    "six",
                    "/c",
                    "Unrelated opening. " + "x" * 750 + "atomic commits",
                    "human",
                ),
            ],
        )

    result = audit(path)
    assert result["ATOMIC_COMMITS"] == {
        "matching_prompts": 3,
        "sessions": 2,
        "projects_with_path": 2,
        "profiles": 2,
        "sample_raw_record_ids": [4, 8, 12],
    }
    assert result["CI_HOSTED"]["sample_raw_record_ids"] == [4]
    assert result["C4"]["matching_prompts"] == 0


def test_audit_command_prints_counts_without_prompt_text(tmp_path, capsys):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE prompts (
                 primary_record_id INTEGER, profile TEXT, session TEXT,
                 project TEXT, text TEXT, authorship TEXT)"""
        )
        db.execute(
            "INSERT INTO prompts VALUES (5,'claude','one','/a',?,'human')",
            ("Run the localpipeline.sh before every commit, and keep it robust.",),
        )
    assert main([str(path)]) == 0
    printed = capsys.readouterr().out
    assert "localpipeline" not in printed
    counts = json.loads(printed)
    assert counts["CI_LOCAL"]["sample_raw_record_ids"] == [5]
    assert counts["ROBUST"]["matching_prompts"] == 1
    assert counts["COVERAGE"]["matching_prompts"] == 0


def test_patterns_observed_in_the_corpus_are_matched(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    examples = {
        "FINISH_ALL": "ok, get all done, run the commands yourself",
        "PLAN_FIRST": "make a plan first, then implement it",
        "SELF_REVIEW": "fix the findings and review yourself",
        "FIX_ALL_FINDINGS": "fix all the high and medium findings, one by one",
        "RELEASE": "push and make a public release",
        "VERSION_BUMP": "atomic commits, and bump the version each time",
        "CRISP": "keep the description crisp, this is way too much text",
        "WATCH_CI": "then watch the CI because i started a new run",
        "MINIMAL_CHANGE": "get it done with minimal changes, leave the rest alone",
        "EVIDENCE": "if you can make your claim testable, then do",
        "PRIVACY_REDACT": "record the demo but redact sensitive information",
        "DOCUMENT_DECISION": "document the decision, then commit",
        "TICKET_TRACE": "make a merge request linked to the ticket",
    }
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE prompts (
                 primary_record_id INTEGER, profile TEXT, session TEXT,
                 project TEXT, text TEXT, authorship TEXT)"""
        )
        db.executemany(
            "INSERT INTO prompts VALUES (?,'claude',?,'/work',?,'human')",
            [(number, name, text) for number, (name, text) in enumerate(examples.items(), start=1)],
        )
    result = audit(path)
    for name in examples:
        assert result[name]["matching_prompts"] >= 1, name
    assert result["C4"]["matching_prompts"] == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("update the dependencies", True),
        ("please pin every dependency", True),
        ("dependencies must be updated", True),
        ("keep all dependencies up to date", True),
        ("run /updateDependencies", True),
        ("dependencies: spin up the server", False),
        ("remove the dependency", False),
        ("update the README", False),
    ],
)
def test_dependency_wording_is_matched_in_either_order(text, expected):
    pattern = re.compile(PATTERNS["DEPENDENCIES"], re.IGNORECASE | re.DOTALL)
    assert bool(pattern.search(text)) is expected


@pytest.mark.parametrize(
    ("theme", "text", "expected"),
    [
        ("ATOMIC_COMMITS", "Atomic, conventional commits please", True),
        ("ATOMIC_COMMITS", "make small atomic commits", True),
        ("ATOMIC_COMMITS", "an atomic write, then review it and commit", False),
        ("ATOMIC_COMMITS", "atomic, small and conventional commits", True),
        ("ATOMIC_COMMITS", "one atomic commit per change", True),
        ("ATOMIC_COMMITS", "commit atomically", True),
        ("ATOMIC_COMMITS", "make the save atomic, then commit", False),
        ("ATOMIC_COMMITS", "make the save atomic and commit", False),
        ("ATOMIC_COMMITS", "use an atomic rename and commit", False),
        ("ATOMIC_COMMITS", "keep the save atomic, commit often", False),
        ("CONVENTIONAL_COMMITS", "keep the conventional layout and commit", False),
        ("CONVENTIONAL_COMMITS", "conventional and atomic git commits", True),
        ("CONVENTIONAL_COMMITS", "conventional, atomic commits", True),
        ("CONVENTIONAL_COMMITS", "use conventional commit messages", True),
        ("CONVENTIONAL_COMMITS", "the conventional way", False),
        ("PRIVACY_REDACT", "don't disclose the path", True),
        ("PRIVACY_REDACT", "don’t disclose the path", True),
        ("PRIVACY_REDACT", "dont disclose the path", True),
        ("PRIVACY_REDACT", "disclose the path", False),
        ("TICKET_TRACE", "open the MR", True),
        ("TICKET_TRACE", "update the mr text", True),
        ("TICKET_TRACE", "thank you Mr Smith", False),
    ],
)
def test_patterns_follow_the_usual_wording(theme, text, expected):
    assert bool(re.search(PATTERNS[theme], text, re.IGNORECASE | re.DOTALL)) is expected
