import json
import sqlite3

import pytest

from recurrence_ranger import classify, derived
from recurrence_ranger.recall import flag, has_run, main


def test_recall_flags_software_instructions_mislabeled_as_unrelated(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT,project TEXT)"
        )
        db.execute("CREATE TABLE relevance (prompt_id INTEGER,label TEXT,model TEXT DEFAULT 'm')")
        db.executemany(
            "INSERT INTO prompts VALUES (?,?,?,?)",
            [
                (1, "create the GitHub Actions pipeline", "human", "/other"),
                (2, "what is the weather?", "human", "/other"),
                (3, "add tests", "human", "/other"),
            ],
        )
        db.executemany(
            "INSERT INTO relevance(prompt_id,label) VALUES (?,?)",
            [(1, "nonsoftware"), (2, "nonsoftware"), (3, "software_instruction")],
        )
    assert flag(path)["flagged"] == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT prompt_id FROM recall_candidates").fetchall() == [(1,)]


def test_recall_requires_an_existing_corpus(tmp_path):
    with pytest.raises(FileNotFoundError):
        flag(tmp_path / "missing.sqlite3")


def test_recall_command_prints_the_flag_count(tmp_path, capsys):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT,project TEXT)"
        )
        db.execute("CREATE TABLE relevance (prompt_id INTEGER,label TEXT,model TEXT DEFAULT 'm')")
        db.execute("INSERT INTO prompts VALUES (1,'improve the coverage','human','/other')")
        db.execute("INSERT INTO relevance(prompt_id,label) VALUES (1,'software_other')")
    assert main([str(path)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"flagged": 1, "rule_version": 1}
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT matched_term FROM recall_candidates").fetchone() == ("coverage",)


def test_a_recall_without_labels_leaves_no_trace(tmp_path, capsys):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT,project TEXT)"
        )
    assert main([str(path)]) == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == (
        "",
        "recurrence-ranger-recall: no such table: relevance\n",
    )
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("prompts",)]


def test_a_recall_that_fails_while_storing_changes_nothing(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE prompts (id INTEGER PRIMARY KEY,text TEXT,authorship TEXT,project TEXT)"
        )
        db.execute("CREATE TABLE relevance (prompt_id INTEGER,label TEXT,model TEXT DEFAULT 'm')")
        db.execute("INSERT INTO prompts VALUES (1,'improve the coverage','human','/other')")
        # Two labels for one prompt make the second flag fail.
        db.executemany(
            "INSERT INTO relevance(prompt_id,label) VALUES (1,?)",
            [("software_other",), ("uncertain",)],
        )
    with pytest.raises(sqlite3.IntegrityError):
        flag(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall() == [
            ("prompts",),
            ("relevance",),
        ]
        db.execute("DELETE FROM relevance WHERE label='uncertain'")
    assert flag(path) == {"flagged": 1, "rule_version": 1}
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO relevance(prompt_id,label) VALUES (1,'uncertain')")
    with pytest.raises(sqlite3.IntegrityError):
        flag(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM recall_candidates").fetchall() == [(1, "coverage", 1)]


@pytest.mark.parametrize(
    ("model", "version", "note", "current"),
    [
        ("m", classify.PROMPT_VERSION, None, True),
        ("m", classify.PROMPT_VERSION - 1, None, False),
        # Only a new run of the model could repair these, and it may fail again.
        ("m", classify.PROMPT_VERSION, f"{derived.MODEL_ERROR} RequestTooLong", True),
        # Decisions made without the model do not depend on the version.
        ("manual", classify.PROMPT_VERSION - 1, None, True),
        ("deterministic", classify.PROMPT_VERSION - 1, None, True),
    ],
)
def test_a_recall_result_counts_only_while_every_label_is_current(model, version, note, current):
    db = sqlite3.connect(":memory:")
    derived.create(db, derived.RELEVANCE)
    db.execute(
        "INSERT INTO relevance VALUES (1,'nonsoftware','m',?,'t',0,NULL)",
        (classify.PROMPT_VERSION,),
    )
    db.execute("INSERT INTO relevance VALUES (2,'nonsoftware',?,?,'t',0,?)", (model, version, note))
    assert has_run(db) is False
    derived.create(db, derived.RECALL_CANDIDATES)
    assert has_run(db) is current
