import sqlite3

import pytest

from recurrence_ranger import classify, derived, extract, recall, report
from recurrence_ranger.corpus import derive
from recurrence_ranger.evidence_audit import audit
from recurrence_ranger.store import Store


def test_the_stage_tables_are_created_once_and_are_idempotent(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY)")
        derived.create(db, *derived.MODEL_TABLES, derived.RECALL_CANDIDATES)
        derived.create(db, *derived.MODEL_TABLES, derived.RECALL_CANDIDATES)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "relevance",
        "extraction_reviews",
        "guideline_occurrences",
        "recall_candidates",
    } <= tables


def test_relevance_keeps_one_row_per_prompt(tmp_path):
    path = tmp_path / "corpus.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY)")
        derived.create(db, derived.RELEVANCE)
        db.execute("INSERT INTO relevance VALUES (1,'software_instruction','m',2,'now',0,NULL)")
        try:
            db.execute("INSERT INTO relevance VALUES (1,'nonsoftware','m',2,'now',0,NULL)")
        except sqlite3.IntegrityError as error:
            assert "relevance.prompt_id" in str(error)
        else:
            raise AssertionError("a prompt must not carry two labels")


def test_the_own_project_condition_excludes_both_projects_and_keeps_the_rest():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE prompts (id INTEGER PRIMARY KEY, project TEXT)")
    db.executemany(
        "INSERT INTO prompts VALUES (?,?)",
        [
            (1, "/home/user/repos/RecurrenceRanger"),
            (2, "/home/user/20260921_MarcelsWishlistForSoftwareProjects/sub"),
            (3, "/home/user/repos/Other"),
            (4, None),
        ],
    )
    condition = derived.outside_own_projects("p.project")
    assert db.execute(f"SELECT p.id FROM prompts p WHERE {condition} ORDER BY p.id").fetchall() == [
        (3,),
        (4,),
    ]


@pytest.mark.parametrize(
    "stage", [classify.classify, extract.extract, recall.flag, report.summarize, audit]
)
def test_no_stage_touches_a_database_that_is_not_a_corpus(tmp_path, stage):
    path = tmp_path / "conversations.sqlite3"
    Store(path).close()
    before = path.read_bytes()
    with pytest.raises(ValueError, match="is not a derived corpus"):
        stage(path)
    assert path.read_bytes() == before
    with pytest.raises(FileNotFoundError, match="no corpus at"):
        stage(tmp_path / "missing.sqlite3")


def test_a_derivation_never_writes_into_a_capture_database(tmp_path):
    source, output = tmp_path / "backup.sqlite3", tmp_path / "conversations.sqlite3"
    Store(source).close()
    Store(output).close()
    before = output.read_bytes()
    with pytest.raises(ValueError, match="holds captured records"):
        derive(source, output)
    assert output.read_bytes() == before


def test_a_derivation_leaves_the_database_of_another_application_alone(tmp_path):
    source, output = tmp_path / "backup.sqlite3", tmp_path / "other-app.sqlite3"
    Store(source).close()
    db = sqlite3.connect(output)
    db.execute("CREATE TABLE relevance (score INTEGER)")
    db.execute("INSERT INTO relevance VALUES (7)")
    db.commit()
    db.close()
    output.chmod(0o644)
    before = output.read_bytes()
    with pytest.raises(ValueError) as refused:
        derive(source, output)
    assert str(refused.value) == f"{output} is not a derived corpus"
    assert output.read_bytes() == before
    assert output.stat().st_mode & 0o777 == 0o644


def test_a_derivation_fills_an_empty_file(tmp_path):
    source, output = tmp_path / "backup.sqlite3", tmp_path / "corpus.sqlite3"
    Store(source).close()
    output.touch(0o644)
    derive(source, output)
    assert report.summarize(output)["watermark"] == 0
    assert output.stat().st_mode & 0o777 == 0o600
