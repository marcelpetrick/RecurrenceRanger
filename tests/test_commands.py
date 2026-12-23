"""What the commands accept, promise in their help and print."""

import json
import re
from pathlib import Path

import pytest

from recurrence_ranger import classify, cli, corpus, evidence_audit, extract, recall, report, stages
from scripts import badges, check_latest, coverage_gate, mutation_gate, tool_versions, versioning

CORPUS = "private derived SQLite database"
MODEL_OPTIONS = (
    "local Ollama generate endpoint; must start with http://127.0.0.1:",
    "requests answered at once by the local model",
    "stop after this many prompts; 0 means no limit",
)
PURPOSE = {
    badges.main: ("badges", "Write the measured coverage and mutation score as badge data"),
    check_latest.main: ("check-latest", "Report pinned development tools that are behind"),
    classify.main: ("recurrence-ranger-classify", classify.__doc__),
    corpus.main: ("recurrence-ranger-corpus", "Derive an auditable prompt corpus"),
    coverage_gate.main: ("coverage-gate", "Fail unless line and branch coverage each reach"),
    evidence_audit.main: ("recurrence-ranger-evidence-audit", "Count direct theme mentions"),
    extract.main: ("recurrence-ranger-extract", extract.__doc__),
    mutation_gate.main: ("mutation-gate", "Fail unless enough mutants were killed"),
    recall.main: ("recurrence-ranger-recall", recall.__doc__),
    report.main: ("recurrence-ranger-report", "Aggregate private corpus coverage"),
    tool_versions.main: ("tool-versions", tool_versions.__doc__),
}
ARGUMENTS = {
    badges.main: (
        "coverage JSON report",
        "JSON written by mutmut export-cicd-stats",
        "directory for the badge files",
    ),
    classify.main: (CORPUS, *MODEL_OPTIONS),
    coverage_gate.main: ("coverage JSON report",),
    evidence_audit.main: (CORPUS,),
    extract.main: (CORPUS, *MODEL_OPTIONS),
    mutation_gate.main: ("JSON written by mutmut export-cicd-stats",),
    recall.main: (CORPUS,),
    report.main: (CORPUS,),
}


def _words(text):
    return " ".join(text.split())


def _help(main, arguments, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "500")
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(SystemExit) as stopped:
        main([*arguments, "--help"])
    assert stopped.value.code == 0
    return _words(capsys.readouterr().out)


@pytest.mark.parametrize("main", PURPOSE, ids=lambda main: main.__module__)
def test_the_help_names_the_command_its_purpose_and_its_arguments(main, monkeypatch, capsys):
    printed = _help(main, [], monkeypatch, capsys)
    name, purpose = PURPOSE[main]
    assert printed.startswith(f"usage: {name} [-h]")
    assert _words(purpose) in printed
    for described in ARGUMENTS.get(main, ()):
        # Followed by the next argument, a heading or the end, and preceded by its name.
        assert re.search(rf"\S {re.escape(described)}(?: -|$| options:| \w+ )", printed), described


def test_the_help_of_the_collecting_commands(monkeypatch, capsys):
    main = cli.main
    assert " JSON source manifest; discovery also checks environment and home" in _help(
        main, [], monkeypatch, capsys
    )
    for command in ("scan", "backfill", "run"):
        assert " stop after this many cycles; useful for validation" in _help(
            main, [command], monkeypatch, capsys
        )


@pytest.mark.parametrize("command", ["scan", "backfill", "run"])
def test_the_documented_defaults_of_the_collecting_commands(command):
    args = vars(cli.build_parser().parse_args([command]))
    assert args == {
        "command": command,
        "db": Path("~/.local/share/recurrence-ranger/conversations.sqlite3"),
        "file_budget_mib": 8,
        "manifest": None,
        "max_cycles": 0,
        "max_files": 32,
        "poll_seconds": 10,
    }
    changed = ["--max-files", "3", "--file-budget-mib", "2", "--max-cycles", "4"]
    args = cli.build_parser().parse_args([command, *changed, "--poll-seconds", "0.5"])
    assert (args.max_files, args.file_budget_mib, args.max_cycles, args.poll_seconds) == (
        3,
        2,
        4,
        0.5,
    )


def test_the_documented_defaults_of_the_model_stages():
    parser = stages.corpus_parser("stage", "purpose")
    stages.add_model_options(parser)
    args = parser.parse_args(["corpus.sqlite3"])
    assert args.corpus == Path("corpus.sqlite3")
    assert stages.model_options(args) == {
        "model": "qwen3.5:4b",
        "endpoint": "http://127.0.0.1:11434/api/generate",
        "batch_size": 5,
        "concurrency": 4,
        "limit": 0,
    }


def test_a_command_is_required(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main([])
    assert stopped.value.code == 2
    assert "the following arguments are required: command" in capsys.readouterr().err


def test_the_version_script_accepts_only_its_two_actions(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["versioning.py", "tag"])
    with pytest.raises(SystemExit):
        versioning.main()
    assert "invalid choice: 'tag'" in capsys.readouterr().err
    monkeypatch.setattr("sys.argv", ["versioning.py", "--help"])
    with pytest.raises(SystemExit):
        versioning.main()
    assert "Bump the patch version and verify" in capsys.readouterr().out


@pytest.mark.parametrize("stage", [classify.main, extract.main])
def test_the_model_stages_pass_on_their_options(stage, monkeypatch, capsys):
    module = classify if stage is classify.main else extract
    seen = []
    monkeypatch.setattr(
        module, module.__name__.rpartition(".")[2], lambda path, **options: seen.append(options)
    )
    given = ["--model", "m", "--endpoint", "e", "--batch-size", "2", "--concurrency", "3"]
    assert stage(["c.sqlite3", *given, "--limit", "9"]) == 0
    assert seen == [{"model": "m", "endpoint": "e", "batch_size": 2, "concurrency": 3, "limit": 9}]


def test_summaries_are_indented_for_reading(capsys):
    assert stages.report_outcome("stage", lambda: {"a": [1]}) == 0
    printed = capsys.readouterr().out
    assert printed == '{\n  "a": [\n    1\n  ]\n}\n'
    assert json.loads(printed) == {"a": [1]}
