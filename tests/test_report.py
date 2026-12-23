import json
import sqlite3

import pytest

from recurrence_ranger import classify, derived, extract, report
from recurrence_ranger.capture import Collector
from recurrence_ranger.corpus import SCHEMA, derive
from recurrence_ranger.recall import flag
from recurrence_ranger.sources import Source
from recurrence_ranger.store import Store


def _line(value):
    return json.dumps(value).encode() + b"\n"


def _prompt(text, uuid, project="/work/project"):
    return {
        "type": "user",
        "sessionId": "s",
        "uuid": uuid,
        "timestamp": f"2026-09-21T00:0{uuid}:00Z",
        "cwd": project,
        "message": {"role": "user", "content": text},
    }


def _corpus(tmp_path):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(
        _line(_prompt("add tests and a README", "1"))
        + _line(_prompt("what is the weather?", "2"))
        + _line(_prompt("pin the dependencies", "3", "/work/RecurrenceRanger"))
    )
    capture_path = tmp_path / "capture.sqlite3"
    store = Store(capture_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(capture_path, corpus_path)
    return corpus_path


def test_summary_reports_stage_progress_and_excludes_this_project(tmp_path, monkeypatch):
    corpus_path = _corpus(tmp_path)
    labels = {
        "add tests and a README": "software_instruction",
        "what is the weather?": "nonsoftware",
        "pin the dependencies": "software_instruction",
    }
    monkeypatch.setattr(
        classify,
        "_request",
        lambda rows, model, endpoint: {row_id: (labels[text], 0) for row_id, text in rows},
    )
    assert classify.classify(corpus_path)["remaining"] == 0
    assert flag(corpus_path)["flagged"] == 0
    monkeypatch.setattr(
        extract,
        "_request",
        lambda rows, model, endpoint: {
            row_id: ["TESTS", "README"] if "tests" in text else ["PIN_VERSIONS"]
            for row_id, text in rows
        },
    )
    assert extract.extract(corpus_path)["remaining"] == 0

    summary = report.summarize(corpus_path)
    assert summary["watermark"] == 3
    assert summary["occurrences"] == [("human", 3)]
    assert summary["prompts_by_profile"] == [("Claude", "human", 3)]
    assert summary["relevance"] == [("nonsoftware", 1), ("software_instruction", 2)]
    assert summary["relevance_model_errors"] == 0
    assert summary["relevance_remaining"] == 0
    assert (summary["recall_ran"], summary["extraction_remaining"]) == (True, 0)
    assert summary["extraction_reviewed"] == 1
    assert summary["extraction_model_errors"] == 0
    assert summary["themes"] == [
        {
            "theme": "README",
            "prompts": 1,
            "sessions": 1,
            "projects_with_path": 1,
            "profiles": 1,
        },
        {
            "theme": "TESTS",
            "prompts": 1,
            "sessions": 1,
            "projects_with_path": 1,
            "profiles": 1,
        },
    ]


def test_an_upgrade_in_place_runs_every_stage_again(tmp_path, monkeypatch):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(
        _line(_prompt("please add tests to the parser", "1")) + _line(_prompt("continue", "2"))
    )
    capture_path = tmp_path / "capture.sqlite3"
    store = Store(capture_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(capture_path, corpus_path)

    def model_answers(label, themes):
        monkeypatch.setattr(
            classify, "_request", lambda rows, *_: {row_id: (label, 0) for row_id, _ in rows}
        )
        monkeypatch.setattr(
            extract, "_request", lambda rows, *_: {row_id: themes for row_id, _ in rows}
        )

    def progress():
        summary = report.summarize(corpus_path)
        names = ("relevance", "relevance_remaining", "recall_ran", "extraction_remaining")
        themes = [(theme["theme"], theme["prompts"]) for theme in summary.get("themes", ())]
        return *(summary[name] for name in names), themes

    model_answers("software_instruction", ["TESTS"])
    # A recall that comes too early fails, and does not count as one that found nothing.
    with pytest.raises(sqlite3.OperationalError, match="^no such table: relevance$"):
        flag(corpus_path)
    assert classify.classify(corpus_path)["remaining"] == 0
    first_labels = [("software_instruction", 1), ("uncertain", 1)]
    assert progress() == (first_labels, 0, False, 1, [])
    with pytest.raises(ValueError, match="^the recall stage has not run on current labels; "):
        extract.extract(corpus_path)
    assert flag(corpus_path)["flagged"] == 0
    assert extract.extract(corpus_path)["reviewed_this_run"] == 1
    complete = (first_labels, 0, True, 0, [("TESTS", 1)])
    assert progress() == complete
    # A repeated run has nothing to do and keeps every result.
    assert classify.classify(corpus_path)["classified_this_run"] == 0
    assert extract.extract(corpus_path)["reviewed_this_run"] == 0
    assert progress() == complete

    with sqlite3.connect(corpus_path) as db:
        db.execute("UPDATE relevance SET prompt_version=prompt_version-1")
        db.execute("UPDATE extraction_reviews SET extractor_version=extractor_version-1")
    assert progress() == (first_labels, 1, False, 1, [("TESTS", 1)])
    # The recall result is still there, but it rests on the outdated label.
    with pytest.raises(ValueError, match="^the recall stage has not run on current labels; "):
        extract.extract(corpus_path)
    model_answers("nonsoftware", ["TESTS", "COVERAGE"])
    assert classify.classify(corpus_path)["classified_this_run"] == 1
    new_labels = [("nonsoftware", 1), ("uncertain", 1)]
    # The review is still stored, but nothing asks for the prompt until recall has flagged it.
    assert progress() == (new_labels, 0, False, 0, [])
    with pytest.raises(ValueError, match="^the recall stage has not run on current labels; "):
        extract.extract(corpus_path)
    assert flag(corpus_path)["flagged"] == 1
    assert progress() == (new_labels, 0, True, 1, [("TESTS", 1)])
    assert extract.extract(corpus_path)["reviewed_this_run"] == 1
    assert progress() == (new_labels, 0, True, 0, [("COVERAGE", 1), ("TESTS", 1)])


def test_summary_omits_stages_that_have_not_run(tmp_path):
    corpus_path = _corpus(tmp_path)
    summary = report.summarize(corpus_path)
    assert summary["parser_version"] == 1
    assert summary["created_at"]
    assert str(tmp_path) in summary["source_path"]
    assert set(summary) == {
        "source_path",
        "watermark",
        "parser_version",
        "created_at",
        "occurrences",
        "prompts_by_profile",
    }


def test_summary_shows_a_skipped_recall_and_what_extraction_still_has_to_read(tmp_path):
    corpus_path = tmp_path / "corpus.sqlite3"
    prompts = [
        (1, "/work", 1, "human"),
        (2, "/work", 2, "human"),
        (3, "/work", 3, "human"),
        (4, "/work", 4, "human"),
        (5, "/work/RecurrenceRanger", 5, "human"),
        (6, "/work", 6, "uncertain"),
    ]
    current = classify.PROMPT_VERSION

    def progress():
        summary = report.summarize(corpus_path)
        # The fourth prompt has no label yet.
        assert summary["relevance_remaining"] == 1
        return summary["recall_ran"], summary["extraction_remaining"]

    with sqlite3.connect(corpus_path) as db:
        db.executescript(SCHEMA)
        db.execute("INSERT INTO corpus_runs VALUES (1,'capture',6,1,'t')")
        db.executemany("INSERT INTO prompts VALUES (?,'Claude','s',NULL,?,'text',?,?)", prompts)
        derived.create(db, derived.RELEVANCE)
        db.executemany(
            "INSERT INTO relevance VALUES (?,?,'m',?,'t',0,NULL)",
            [
                (1, "software_instruction", current),
                (2, "software_instruction", current),
                (3, "nonsoftware", current),
                (5, "software_instruction", current),
                (6, "software_instruction", current),
            ],
        )
    assert progress() == (False, 2)
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, derived.RECALL_CANDIDATES)
        db.execute("INSERT INTO recall_candidates VALUES (3,'tests',1)")
    assert progress() == (True, 3)
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, derived.EXTRACTION_REVIEWS, derived.GUIDELINE_OCCURRENCES)
        db.executemany(
            "INSERT INTO extraction_reviews VALUES (?,'m',?,'t',NULL)",
            [(1, extract.EXTRACTOR_VERSION), (2, extract.EXTRACTOR_VERSION - 1)],
        )
    # The answer of the earlier extractor version is asked again, so it is still open.
    assert progress() == (True, 2)


def test_summary_rejects_a_database_without_a_corpus_run(tmp_path):
    path = tmp_path / "empty.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(SCHEMA)
    with pytest.raises(ValueError, match="no corpus run"):
        report.summarize(path)


def test_report_command_prints_json(tmp_path, capsys):
    corpus_path = _corpus(tmp_path)
    assert report.main([str(corpus_path)]) == 0
    assert json.loads(capsys.readouterr().out)["watermark"] == 3


def test_only_a_failed_answer_counts_as_a_model_error(tmp_path):
    corpus_path = _corpus(tmp_path)
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, *derived.MODEL_TABLES)
        db.execute("UPDATE prompts SET project='/work/project'")
        for prompt_id, note in (
            (1, None),
            (2, "no themes"),
            (3, f"{derived.MODEL_ERROR} KeyError"),
        ):
            db.execute(
                "INSERT INTO relevance VALUES (?,'software_instruction','m',1,'t',0,?)",
                (prompt_id, note),
            )
            db.execute("INSERT INTO extraction_reviews VALUES (?,'m',1,'t',?)", (prompt_id, note))
    summary = report.summarize(corpus_path)
    assert summary["relevance_model_errors"] == 1
    assert summary["extraction_model_errors"] == 1
    assert summary["extraction_reviewed"] == 3


def test_a_corpus_labelled_before_the_note_column_is_reported(tmp_path):
    corpus_path = _corpus(tmp_path)
    with sqlite3.connect(corpus_path) as db:
        db.execute(
            """CREATE TABLE relevance (
                 prompt_id INTEGER PRIMARY KEY, label TEXT NOT NULL, model TEXT NOT NULL,
                 prompt_version INTEGER NOT NULL, classified_at TEXT NOT NULL,
                 truncated INTEGER NOT NULL DEFAULT 0)"""
        )
        db.executemany(
            "INSERT INTO relevance VALUES (?,?,'m',?,'t',0)",
            [
                (1, "software_instruction", classify.PROMPT_VERSION),
                (2, "nonsoftware", classify.PROMPT_VERSION),
            ],
        )
    summary = report.summarize(corpus_path)
    stages = ("relevance", "relevance_model_errors", "relevance_remaining", "recall_ran")
    assert {name: summary[name] for name in (*stages, "extraction_remaining")} == {
        "relevance": [("nonsoftware", 1), ("software_instruction", 1)],
        "relevance_model_errors": 0,
        "relevance_remaining": 1,
        "recall_ran": False,
        "extraction_remaining": 1,
    }


def test_recall_flags_that_rest_on_outdated_labels_are_not_counted(tmp_path, monkeypatch):
    corpus_path = _corpus(tmp_path)
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, derived.RELEVANCE, derived.RECALL_CANDIDATES)
        db.executemany(
            "INSERT INTO relevance VALUES (?,?,'m',?,'t',0,NULL)",
            [
                (1, "software_instruction", classify.PROMPT_VERSION - 1),
                (2, "nonsoftware", classify.PROMPT_VERSION - 1),
            ],
        )
        db.execute("INSERT INTO recall_candidates VALUES (2,'tests',1)")
    summary = report.summarize(corpus_path)
    names = ("relevance_remaining", "recall_ran", "extraction_remaining")
    assert [summary[name] for name in names] == [3, False, 1]
    monkeypatch.setattr(extract, "_request", lambda *args: pytest.fail("must not ask"))
    with pytest.raises(ValueError, match="^the recall stage has not run on current labels; "):
        extract.extract(corpus_path)
    with sqlite3.connect(corpus_path) as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE name='extraction_reviews'")
        assert names.fetchall() == []
