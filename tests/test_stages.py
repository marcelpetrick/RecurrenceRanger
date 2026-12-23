import importlib
import json
import sqlite3
import tomllib
from pathlib import Path

import pytest

from recurrence_ranger import localmodel, stages

PROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
SCRIPTS = tomllib.loads(PROJECT.read_text(encoding="utf-8"))["project"]["scripts"]


def test_a_summary_is_printed_as_json(capsys):
    assert stages.report_outcome("stage", lambda: {"count": 1}) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == {"count": 1}
    assert printed.err == ""


@pytest.mark.parametrize(
    "error", [ValueError("bad"), FileNotFoundError("bad"), localmodel.EndpointUnavailable("bad")]
)
def test_an_expected_failure_is_one_line_and_a_failing_exit_code(capsys, error):
    def fail():
        raise error

    assert stages.report_outcome("stage", fail) == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == ("", "stage: bad\n")


def test_only_model_decisions_of_another_version_are_outdated():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE decisions (id INTEGER, model TEXT, version INTEGER)")
    db.executemany(
        "INSERT INTO decisions VALUES (?,?,?)",
        [(1, "m", 1), (2, "m", 2), (3, "m", 3), (4, "deterministic", 1), (5, "manual", 1)],
    )
    condition = stages.outdated("version", 2)
    assert db.execute(f"SELECT id FROM decisions WHERE {condition} ORDER BY id").fetchall() == [
        (1,),
        (3,),
    ]


def test_model_options_have_the_documented_defaults():
    parser = stages.corpus_parser("stage", "what it does")
    stages.add_model_options(parser)
    assert stages.model_options(parser.parse_args(["corpus.sqlite3"])) == {
        "model": "qwen3.5:4b",
        "endpoint": "http://127.0.0.1:11434/api/generate",
        "batch_size": 5,
        "concurrency": 4,
        "limit": 0,
    }
    given = ["c", "--model", "m", "--endpoint", "e", "--batch-size", "2"]
    given += ["--concurrency", "3", "--limit", "7"]
    assert stages.model_options(parser.parse_args(given)) == {
        "model": "m",
        "endpoint": "e",
        "batch_size": 2,
        "concurrency": 3,
        "limit": 7,
    }


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_every_installed_command_exists_under_the_name_it_prints(name, capsys):
    module, function = SCRIPTS[name].split(":")
    with pytest.raises(SystemExit) as stopped:
        getattr(importlib.import_module(module), function)(["--help"])
    assert stopped.value.code == 0
    assert capsys.readouterr().out.startswith(f"usage: {name} ")


@pytest.mark.parametrize("name", sorted(set(SCRIPTS) - {"recurrence-ranger"}))
def test_every_stage_reports_a_missing_database_without_a_traceback(name, tmp_path, capsys):
    module, function = SCRIPTS[name].split(":")
    arguments = [str(tmp_path / "missing.sqlite3")]
    if name == "recurrence-ranger-corpus":
        arguments.append(str(tmp_path / "corpus.sqlite3"))
    assert getattr(importlib.import_module(module), function)(arguments) == 1
    assert capsys.readouterr().err.startswith(f"{name}: ")
