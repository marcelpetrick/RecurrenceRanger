import json
import os
import sqlite3

import pytest

from recurrence_ranger import classify, derived, evidence_audit, extract, recall, report
from recurrence_ranger.capture import Collector
from recurrence_ranger.corpus import (
    Candidate,
    Prompt,
    Turn,
    _decision,
    _matches,
    _seconds,
    _stands_for,
    derive,
)
from recurrence_ranger.corpus import main as corpus_main
from recurrence_ranger.normalize import PARSER_VERSION
from recurrence_ranger.sources import Source
from recurrence_ranger.store import Store


def _line(value):
    return json.dumps(value).encode() + b"\n"


def test_corpus_excludes_tool_results_and_reconciles_history(tmp_path):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(
        _line(
            {
                "type": "user",
                "sessionId": "s",
                "timestamp": "2026-09-21T00:00:00Z",
                "message": {"role": "user", "content": "add tests"},
            }
        )
        + _line(
            {
                "type": "user",
                "sessionId": "s",
                "timestamp": "2026-09-21T00:00:01Z",
                "toolUseResult": {"stdout": "secret"},
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "content": "secret"}],
                },
            }
        )
        + _line(
            {
                "type": "user",
                "sessionId": "s",
                "timestamp": "2026-09-21T00:02:00Z",
                "message": {"role": "user", "content": "add tests"},
            }
        )
    )
    (home / "history.jsonl").write_bytes(
        _line({"sessionId": "s", "timestamp": 1789948800000, "display": "add tests"})
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    output_path = tmp_path / "corpus.sqlite3"
    summary = derive(source_path, output_path)
    assert summary["watermark"] == 4
    with sqlite3.connect(output_path) as db:
        assert db.execute("SELECT COUNT(*) FROM prompts").fetchone()[0] == 2
        decisions = db.execute(
            "SELECT decision,COUNT(*) FROM occurrences GROUP BY decision"
        ).fetchall()
        assert decisions == [
            ("duplicate", 1),
            ("excluded", 1),
            ("human", 2),
        ]
        assert db.execute("SELECT COUNT(*) FROM prompts WHERE text='secret'").fetchone()[0] == 0
    assert output_path.stat().st_mode & 0o777 == 0o600


def test_generated_context_is_not_treated_as_human_input():
    claude = Candidate(1, "Claude", "claude", "s", "user", None, None, "run tests")
    raw = _line({"promptSource": "sdk", "message": {"content": "run tests"}})
    assert _decision(claude, raw) == ("excluded", "generated system or SDK prompt")
    codex = Candidate(
        2, "Codex", "codex", "s", "message", None, None, "# AGENTS.md instructions for /repo"
    )
    assert _decision(codex, b"{}") == ("excluded", "generated context or notification")
    subagent = Candidate(
        3, "Codex", "codex", "child", "message", None, None, "review the branch", "subagent"
    )
    assert _decision(subagent, b"{}") == ("excluded", "Codex subagent task")
    probe = Candidate(4, "Codex", "codex", "probe", "message", None, None, "1+1", "exec")
    assert _decision(probe, b"{}") == ("excluded", "automated Codex exec session")


def test_codex_session_metadata_excludes_subagent_prompts(tmp_path):
    session = "12345678-1234-1234-1234-123456789012"
    home = tmp_path / "codex"
    path = home / "sessions" / f"rollout-2026-09-21T00-00-00-{session}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(
        _line(
            {"type": "session_meta", "payload": {"id": session, "source": {"subagent": "review"}}}
        )
        + _line(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "review the branch"}],
                },
            }
        )
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("codex", "Codex", home, "test")])
    store.close()
    output_path = tmp_path / "corpus.sqlite3"
    derive(source_path, output_path)
    with sqlite3.connect(output_path) as db:
        assert db.execute("SELECT COUNT(*) FROM prompts").fetchone()[0] == 0
        assert db.execute("SELECT decision,reason FROM occurrences").fetchall() == [
            ("excluded", "Codex subagent task")
        ]


def test_uncertain_and_generated_records_are_kept_apart():
    def claude(record, text="run tests", kind="user"):
        return _decision(
            Candidate(1, "Claude", "claude", "s", kind, None, None, text), _line(record)
        )

    assert claude({"message": {"content": "run tests"}}) == (
        "human",
        "prompt-oriented source record",
    )
    assert _decision(
        Candidate(1, "Claude", "claude", "s", "user", None, None, "run tests"), b"{broken"
    ) == ("uncertain", "raw record cannot be parsed")
    assert claude({"toolUseResult": {"stdout": "x"}}) == ("excluded", "tool result")
    assert claude({"isCompactSummary": True}) == ("excluded", "generated compaction summary")
    assert claude({"isVisibleInTranscriptOnly": True}) == (
        "excluded",
        "generated compaction summary",
    )
    assert claude({"isMeta": True}) == ("excluded", "generated metadata")
    assert claude({"isSidechain": True}) == ("excluded", "subagent sidechain")
    assert claude({"message": {"content": [{"type": "image", "source": {}}]}}) == (
        "uncertain",
        "mixed or nontext content",
    )
    assert claude({"message": {"content": "  "}}, text="  ") == (
        "uncertain",
        "no text; inspect raw content or attachment",
    )
    assert claude({}, text=None) == ("uncertain", "no text; inspect raw content or attachment")
    assert claude({}, text="<command-message>compacting</command-message>") == (
        "uncertain",
        "command expansion or attachment",
    )
    assert claude({}, text="[Image: screenshot.png]") == (
        "uncertain",
        "command expansion or attachment",
    )


def test_prompts_without_comparable_timestamps_stay_separate(tmp_path):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(
        _line({"type": "user", "sessionId": "s", "message": {"role": "user", "content": "add CI"}})
    )
    (home / "history.jsonl").write_bytes(
        _line({"sessionId": "s", "timestamp": "not a timestamp", "display": "add CI"})
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    output_path = tmp_path / "corpus.sqlite3"
    assert derive(source_path, output_path)["prompts"] == [("human", 2)]


def test_derivation_rejects_a_shared_path_and_a_negative_watermark(tmp_path):
    path = tmp_path / "capture.sqlite3"
    Store(path).close()
    with pytest.raises(ValueError, match="must differ"):
        derive(path, path)
    with pytest.raises(ValueError, match="watermark must be nonnegative"):
        derive(path, tmp_path / "corpus.sqlite3", -1)


def test_a_watermark_beyond_the_last_record_is_refused(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests", "add docs"])
    corpus_path = tmp_path / "corpus.sqlite3"
    with pytest.raises(ValueError) as refused:
        derive(source_path, corpus_path, 3)
    assert str(refused.value) == "watermark 3 is beyond the last raw record 2"
    assert not corpus_path.exists()
    assert derive(source_path, corpus_path, 2)["watermark"] == 2


def test_an_explicit_watermark_freezes_the_input(tmp_path):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(
        _line({"type": "user", "sessionId": "s", "message": {"role": "user", "content": "first"}})
        + _line(
            {"type": "user", "sessionId": "s", "message": {"role": "user", "content": "second"}}
        )
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    summary = derive(source_path, tmp_path / "corpus.sqlite3", 1)
    assert summary["watermark"] == 1
    assert summary["prompts"] == [("human", 1)]


def test_unreadable_codex_headers_do_not_exclude_prompts(tmp_path):
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    message = _line(
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "add tests"}],
            },
        }
    )
    uuid = "12345678-1234-1234-1234-12345678901"
    (sessions / f"rollout-a-{uuid}1.jsonl").write_bytes(b"not json\n" + message)
    (sessions / f"rollout-f-{uuid}6.jsonl").write_bytes(b"[]\n" + message)
    (sessions / f"rollout-g-{uuid}7.jsonl").write_bytes(b"9" * 5000 + b"\n" + message)
    (sessions / f"rollout-b-{uuid}2.jsonl").write_bytes(
        _line({"type": "session_meta", "payload": {"cwd": "/repo"}}) + message
    )
    (sessions / f"rollout-c-{uuid}3.jsonl").write_bytes(
        _line({"type": "event_msg", "payload": {"type": "token_count"}}) + message
    )
    (sessions / f"rollout-d-{uuid}4.jsonl").write_bytes(
        _line({"type": "session_meta", "payload": {"id": f"{uuid}4", "source": "exec"}}) + message
    )
    (sessions / f"rollout-e-{uuid}5.jsonl").write_bytes(
        _line({"type": "session_meta", "payload": {"id": f"{uuid}5", "source": {"cli": {}}}})
        + message
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("codex", "Codex", home, "test")])
    store.close()
    output_path = tmp_path / "corpus.sqlite3"
    assert derive(source_path, output_path)["prompts"] == [("human", 6)]
    with sqlite3.connect(output_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM occurrences WHERE reason='automated Codex exec session'"
        ).fetchone() == (1,)


def test_corpus_command_prints_the_summary(tmp_path, capsys):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(
        _line({"type": "user", "sessionId": "s", "message": {"role": "user", "content": "add CI"}})
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    output_path = tmp_path / "corpus.sqlite3"
    assert corpus_main([str(source_path), str(output_path), "--watermark", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["watermark"] == 1


def _capture_with(tmp_path, prompts):
    home = tmp_path / "claude"
    transcript = home / "projects" / "one.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_bytes(
        b"".join(
            _line(
                {
                    "type": "user",
                    "sessionId": "s",
                    "uuid": f"u{number}",
                    "timestamp": f"2026-09-22T10:0{number}:00Z",
                    "message": {"role": "user", "content": text},
                }
            )
            for number, text in enumerate(prompts, start=1)
        )
    )
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", home, "test")])
    store.close()
    return source_path, transcript


def _label(db, prompt_id, label="software_instruction", note=None, model="m", version=None):
    """Store a label as an earlier run left it, by default one of the current version."""
    version = classify.PROMPT_VERSION if version is None else version
    db.execute(
        "INSERT INTO relevance VALUES (?,?,?,?,'earlier',0,?)",
        (prompt_id, label, model, version, note),
    )


def _review(db, prompt_id, note=None, version=None, model="m"):
    version = extract.EXTRACTOR_VERSION if version is None else version
    db.execute(
        "INSERT INTO extraction_reviews VALUES (?,?,?,'earlier',?)",
        (prompt_id, model, version, note),
    )


def test_model_decisions_are_carried_across_a_rederivation(tmp_path):
    source_path, transcript = _capture_with(tmp_path, ["add tests", "write the README"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    with sqlite3.connect(corpus_path) as db:
        db.execute(derived.RELEVANCE)
        db.execute(derived.EXTRACTION_REVIEWS)
        db.execute(derived.GUIDELINE_OCCURRENCES)
        for prompt_id, text in db.execute("SELECT id,text FROM prompts ORDER BY id").fetchall():
            _label(db, prompt_id)
            # Extraction had only reached the first prompt, as in a partially finished run.
            if "tests" in text:
                _review(db, prompt_id)
                db.execute("INSERT INTO guideline_occurrences VALUES (?,'TESTS')", (prompt_id,))

    # A later session appends one more prompt, so the corpus is derived again.
    with transcript.open("ab") as handle:
        for number, later in enumerate(("pin the dependencies", "add the badges"), start=3):
            handle.write(
                _line(
                    {
                        "type": "user",
                        "sessionId": "s",
                        "uuid": f"u{number}",
                        "timestamp": f"2026-09-22T10:3{number}:00Z",
                        "message": {"role": "user", "content": later},
                    }
                )
            )
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", tmp_path / "claude", "test")])
    store.close()

    summary = derive(source_path, corpus_path, carry_labels=True)
    assert summary["carried_decisions"] == 2
    with sqlite3.connect(corpus_path) as db:
        assert db.execute(
            """SELECT p.text,r.label,r.classified_at FROM prompts p
               JOIN relevance r ON r.prompt_id=p.id ORDER BY p.text"""
        ).fetchall() == [
            ("add tests", "software_instruction", "earlier"),
            ("write the README", "software_instruction", "earlier"),
        ]
        assert db.execute(
            """SELECT p.text,g.theme FROM prompts p
               JOIN guideline_occurrences g ON g.prompt_id=p.id ORDER BY p.text"""
        ).fetchall() == [("add tests", "TESTS")]
        # The prompt that was labelled but not yet reviewed stays waiting for extraction.
        assert db.execute(
            """SELECT COUNT(*) FROM prompts p JOIN relevance r ON r.prompt_id=p.id
               LEFT JOIN extraction_reviews x ON x.prompt_id=p.id WHERE x.prompt_id IS NULL"""
        ).fetchone() == (1,)
        # The new prompts have no decision yet, so the next model run picks them up.
        assert db.execute(
            """SELECT COUNT(*) FROM prompts p LEFT JOIN relevance r ON r.prompt_id=p.id
               WHERE r.prompt_id IS NULL"""
        ).fetchone() == (2,)


def test_decisions_are_dropped_by_default_and_when_the_text_changed(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    with sqlite3.connect(corpus_path) as db:
        db.execute(derived.RELEVANCE)
        _label(db, 1)
    assert derive(source_path, corpus_path)["carried_decisions"] == 0
    with sqlite3.connect(corpus_path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "relevance" not in tables

    other_source, _ = _capture_with(tmp_path / "second", ["add integration tests"])
    with sqlite3.connect(corpus_path) as db:
        db.execute(derived.RELEVANCE)
        _label(db, 1)
    assert derive(other_source, corpus_path, carry_labels=True)["carried_decisions"] == 0


def test_the_command_can_carry_labels(tmp_path, capsys):
    source_path, _ = _capture_with(tmp_path, ["add tests"])
    corpus_path = tmp_path / "corpus.sqlite3"
    assert corpus_main([str(source_path), str(corpus_path), "--carry-labels"]) == 0
    assert json.loads(capsys.readouterr().out)["carried_decisions"] == 0


def test_a_corpus_without_extracted_themes_still_carries_its_labels(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    with sqlite3.connect(corpus_path) as db:
        db.execute(derived.RELEVANCE)
        db.execute(derived.EXTRACTION_REVIEWS)
        _label(db, 1, "software_other")
        _review(db, 1, "no themes")
    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 1
    with sqlite3.connect(corpus_path) as db:
        assert db.execute("SELECT label FROM relevance").fetchall() == [("software_other",)]
        assert db.execute("SELECT note FROM extraction_reviews").fetchall() == [("no themes",)]
        assert db.execute("SELECT COUNT(*) FROM guideline_occurrences").fetchone() == (0,)


def test_labels_without_a_note_column_are_carried(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    label = (1, "software_instruction", "m", classify.PROMPT_VERSION, "earlier", 1)
    with sqlite3.connect(corpus_path) as db:
        db.execute(
            """CREATE TABLE relevance (
                 prompt_id INTEGER PRIMARY KEY, label TEXT NOT NULL, model TEXT NOT NULL,
                 prompt_version INTEGER NOT NULL, classified_at TEXT NOT NULL,
                 truncated INTEGER NOT NULL DEFAULT 0)"""
        )
        db.execute("INSERT INTO relevance VALUES (?,?,?,?,?,?)", label)
    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 1
    with sqlite3.connect(corpus_path) as db:
        assert db.execute("SELECT * FROM relevance").fetchall() == [(*label, None)]


def test_a_failed_rederivation_keeps_the_earlier_model_decisions(tmp_path, monkeypatch):
    source_path, _ = _capture_with(tmp_path, ["add tests"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    with sqlite3.connect(corpus_path) as db:
        db.execute(derived.RELEVANCE)
        _label(db, 1)

    def fail(*_args):
        raise sqlite3.IntegrityError("interrupted")

    monkeypatch.setattr("recurrence_ranger.corpus._carry", fail)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        derive(source_path, corpus_path, carry_labels=True)
    with sqlite3.connect(corpus_path) as db:
        assert db.execute("SELECT prompt_id,label FROM relevance").fetchall() == [
            (1, "software_instruction")
        ]


def test_a_prompt_repeated_in_one_session_carries_one_set_of_decisions(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests", "add tests"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    with sqlite3.connect(corpus_path) as db:
        for statement in derived.MODEL_TABLES:
            db.execute(statement)
        for prompt_id, label in ((1, "software_instruction"), (2, "uncertain")):
            _label(db, prompt_id, label)
            _review(db, prompt_id)
        # Both earlier prompts carry the same theme, which used to be inserted twice.
        db.execute("INSERT INTO guideline_occurrences VALUES (1,'TESTS')")
        db.execute("INSERT INTO guideline_occurrences VALUES (2,'TESTS')")
        db.execute("INSERT INTO guideline_occurrences VALUES (2,'README')")

    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 2
    with sqlite3.connect(corpus_path) as db:
        assert db.execute("SELECT label FROM relevance ORDER BY prompt_id").fetchall() == [
            ("software_instruction",),
            ("software_instruction",),
        ]
        assert db.execute(
            "SELECT prompt_id,theme FROM guideline_occurrences ORDER BY prompt_id"
        ).fetchall() == [(1, "TESTS"), (2, "TESTS")]


def test_a_codex_header_nested_too_deeply_does_not_stop_the_derivation(tmp_path):
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    message = _line(
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "add tests"},
        }
    )
    deep = b"[" * 1_000_000 + b"]" * 1_000_000 + b"\n"
    (sessions / "rollout-a-12345678-1234-1234-1234-123456789012.jsonl").write_bytes(deep + message)
    source_path = tmp_path / "capture.sqlite3"
    store = Store(source_path)
    Collector(store).scan_once([Source("codex", "Codex", home, "test")])
    store.close()
    assert derive(source_path, tmp_path / "corpus.sqlite3")["prompts"] == [("human", 1)]


def _derived_prompts(source_path, output_path):
    derive(source_path, output_path)
    with sqlite3.connect(output_path) as db:
        return (
            db.execute("SELECT text FROM prompts ORDER BY id").fetchall(),
            db.execute("SELECT reason FROM occurrences WHERE decision='duplicate'").fetchall(),
        )


def test_an_archived_transcript_does_not_count_its_prompts_twice(tmp_path):
    session = "12345678-1234-1234-1234-123456789012"
    home = tmp_path / "codex"
    active = home / "sessions" / f"rollout-2026-09-21T00-00-00-{session}.jsonl"
    active.parent.mkdir(parents=True)
    turn = _line(
        {
            "type": "response_item",
            "timestamp": "2026-09-21T00:00:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "add tests"}],
            },
        }
    )
    # The same line twice in one file is a repeated turn and must stay two prompts.
    active.write_bytes(turn + turn)
    store = Store(tmp_path / "capture.sqlite3")
    collector = Collector(store)
    source = Source("codex", "Codex", home, "test")
    collector.scan_once([source])
    (home / "archived_sessions").mkdir()
    active.rename(home / "archived_sessions" / active.name)
    collector.scan_once([source])
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone() == (4,)
    store.close()
    prompts, reasons = _derived_prompts(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")
    assert prompts == [("add tests",), ("add tests",)]
    assert reasons == [("copy of record 1",), ("copy of record 2",)]


def test_a_rewritten_transcript_adds_only_its_new_prompts(tmp_path):
    home = tmp_path / "claude"
    path = home / "projects" / "one.jsonl"
    path.parent.mkdir(parents=True)

    def turn(uuid, text, **extra):
        message = {"role": "user", "content": text}
        return _line({"type": "user", "sessionId": "s", "uuid": uuid, "message": message, **extra})

    path.write_bytes(turn("one", "add tests"))
    store = Store(tmp_path / "capture.sqlite3")
    collector = Collector(store)
    source = Source("claude", "Claude", home, "test")
    collector.scan_once([source])
    rewritten = path.with_suffix(".new")
    # The rewrite changes the line of the first turn, but its message id stays the same.
    rewritten.write_bytes(turn("one", "add tests", version=2) + turn("two", "add docs"))
    rewritten.replace(path)
    collector.scan_once([source])
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone() == (3,)
    store.close()
    prompts, reasons = _derived_prompts(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")
    assert prompts == [("add tests",), ("add docs",)]
    assert reasons == [("copy of record 1",)]


def test_a_failed_answer_is_not_carried_over_a_real_one(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests", "add tests", "add docs"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    failed = f"{derived.MODEL_ERROR} ValueError"
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, *derived.MODEL_TABLES)
        _label(db, 1, "uncertain", failed)
        _label(db, 2)
        _label(db, 3)
        _review(db, 2)
        _review(db, 3, failed)
        db.execute("INSERT INTO guideline_occurrences VALUES (2,'TESTS')")
    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 3
    with sqlite3.connect(corpus_path) as db:
        assert db.execute("SELECT DISTINCT label,note FROM relevance").fetchall() == [
            ("software_instruction", None)
        ]
        # The failed review of the third prompt is left open for the next run.
        assert db.execute("SELECT prompt_id FROM extraction_reviews").fetchall() == [(1,), (2,)]


def test_only_model_answers_to_the_current_question_are_carried(tmp_path):
    texts = ["current", "outdated", "by rule", "by hand", "outdated review"]
    source_path, _ = _capture_with(tmp_path, texts)
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    label, review = classify.PROMPT_VERSION, extract.EXTRACTOR_VERSION
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, *derived.MODEL_TABLES)
        _label(db, 1)
        _label(db, 2, version=label - 1)
        _label(db, 3, "uncertain", "exact short input", "deterministic", label - 1)
        _label(db, 4, "nonsoftware", "checked", "manual", label - 1)
        _label(db, 5)
        _review(db, 1)
        _review(db, 3, "by rule", review - 1, "deterministic")
        _review(db, 4, "checked", review - 1, "manual")
        _review(db, 5, version=review - 1)
        db.execute("INSERT INTO guideline_occurrences VALUES (1,'TESTS')")
        db.execute("INSERT INTO guideline_occurrences VALUES (4,'COVERAGE')")
        db.execute("INSERT INTO guideline_occurrences VALUES (5,'README')")
    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 4
    with sqlite3.connect(corpus_path) as db:
        assert db.execute("SELECT * FROM relevance ORDER BY prompt_id").fetchall() == [
            (1, "software_instruction", "m", label, "earlier", 0, None),
            (3, "uncertain", "deterministic", label - 1, "earlier", 0, "exact short input"),
            (4, "nonsoftware", "manual", label - 1, "earlier", 0, "checked"),
            (5, "software_instruction", "m", label, "earlier", 0, None),
        ]
        assert db.execute("SELECT * FROM extraction_reviews ORDER BY prompt_id").fetchall() == [
            (1, "m", review, "earlier", None),
            (3, "deterministic", review - 1, "earlier", "by rule"),
            (4, "manual", review - 1, "earlier", "checked"),
        ]
        assert db.execute("SELECT * FROM guideline_occurrences ORDER BY prompt_id").fetchall() == [
            (1, "TESTS"),
            (4, "COVERAGE"),
        ]


def test_labels_set_by_hand_hold_through_every_stage(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["continue", "make a plan first", "/exit"])
    corpus_path = tmp_path / "corpus.sqlite3"
    derive(source_path, corpus_path)
    failed = f"{derived.MODEL_ERROR} ValueError"
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, *derived.MODEL_TABLES)
        _label(db, 1, "software_instruction", None, "manual")
        _label(db, 2, "software_instruction", failed, "manual")
        _review(db, 2, failed, model="manual")
        db.execute("INSERT INTO guideline_occurrences VALUES (2,'PLAN_FIRST')")
    audited = evidence_audit.audit(corpus_path)
    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 2
    labels = [("nonsoftware", 1), ("software_instruction", 2)]
    assert classify.classify(corpus_path)["labels"] == labels
    assert recall.flag(corpus_path)["flagged"] == 0
    with sqlite3.connect(corpus_path) as db:
        assert db.execute(
            "SELECT prompt_id,label,model,note FROM relevance ORDER BY prompt_id"
        ).fetchall() == [
            (1, "software_instruction", "manual", None),
            (2, "software_instruction", "manual", failed),
            (3, "nonsoftware", "deterministic", "exact short input"),
        ]
        assert db.execute("SELECT prompt_id,model,note FROM extraction_reviews").fetchall() == [
            (2, "manual", failed)
        ]
        assert db.execute("SELECT * FROM guideline_occurrences").fetchall() == [(2, "PLAN_FIRST")]
    summary = report.summarize(corpus_path)
    assert summary["relevance"] == labels
    assert (summary["relevance_model_errors"], summary["extraction_model_errors"]) == (0, 0)
    # Only the short input that was labelled an instruction by hand is left to extract.
    assert (summary["relevance_remaining"], summary["extraction_remaining"]) == (0, 1)
    assert evidence_audit.audit(corpus_path) == audited


def test_a_prompt_of_uncertain_authorship_gets_no_carried_decision(tmp_path):
    source_path, transcript = _capture_with(tmp_path, ["add tests"])
    attachment = [{"type": "image"}, {"type": "text", "text": "add tests"}]
    with transcript.open("ab") as handle:
        handle.write(
            _line(
                {
                    "type": "user",
                    "sessionId": "s",
                    "uuid": "u9",
                    "timestamp": "2026-09-22T11:00:00Z",
                    "message": {"role": "user", "content": attachment},
                }
            )
        )
    store = Store(source_path)
    Collector(store).scan_once([Source("claude", "Claude", tmp_path / "claude", "test")])
    store.close()
    corpus_path = tmp_path / "corpus.sqlite3"
    assert derive(source_path, corpus_path)["prompts"] == [("human", 1), ("uncertain", 1)]
    with sqlite3.connect(corpus_path) as db:
        derived.create(db, *derived.MODEL_TABLES)
        _label(db, 1)
    assert derive(source_path, corpus_path, carry_labels=True)["carried_decisions"] == 1
    with sqlite3.connect(corpus_path) as db:
        assert db.execute(
            "SELECT p.authorship FROM relevance r JOIN prompts p ON p.id=r.prompt_id"
        ).fetchall() == [("human",)]


def _claude_turn(uuid, text, session="s", **extra):
    return _line(
        {
            "type": "user",
            "sessionId": session,
            "uuid": uuid,
            "timestamp": "2026-09-21T00:00:00Z",
            "message": {"role": "user", "content": text},
            **extra,
        }
    )


def _history(text, session="s", milliseconds=1789948801000):
    return _line({"sessionId": session, "timestamp": milliseconds, "display": text})


def _derived_from(tmp_path, homes):
    """Capture homes given as {profile: {relative path: content}} and derive their corpus."""
    store = Store(tmp_path / "capture.sqlite3")
    collector = Collector(store)
    for profile, files in homes.items():
        source = Source("claude", profile, tmp_path / profile, "test")
        for name, content in files.items():
            path = tmp_path / profile / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            collector.scan_file(source, path)
    store.close()
    derive(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")
    db = sqlite3.connect(tmp_path / "corpus.sqlite3")
    prompts = db.execute("SELECT profile,session,text,authorship FROM prompts ORDER BY id")
    occurrences = db.execute("SELECT decision,reason FROM occurrences ORDER BY record_id")
    result = prompts.fetchall(), occurrences.fetchall()
    db.close()
    return result


def test_a_forked_session_does_not_count_the_shared_turns_again(tmp_path):
    prompts, occurrences = _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", "add tests"),
                "projects/a/two.jsonl": _claude_turn("u1", "add tests", "fork")
                + _claude_turn("u2", "add docs", "fork"),
            }
        },
    )
    assert sorted(prompts) == [
        ("Work", "fork", "add docs", "human"),
        ("Work", "s", "add tests", "human"),
    ]
    assert [decision for decision, _ in occurrences].count("duplicate") == 1


def test_a_copied_home_does_not_count_its_prompts_again(tmp_path):
    files = {
        "projects/a/one.jsonl": _claude_turn("u1", "add tests"),
        "history.jsonl": _history("add tests") + _history("typed elsewhere"),
    }
    prompts, occurrences = _derived_from(tmp_path, {"Work": files, "Copy": files})
    assert sorted(text for _, _, text, _ in prompts) == ["add tests", "typed elsewhere"]
    assert {profile for profile, *_ in prompts} == {"Work"}
    assert [decision for decision, _ in occurrences].count("duplicate") == 4


def test_a_copied_transcript_still_absorbs_the_history_of_its_own_session(tmp_path):
    prompts, _ = _derived_from(
        tmp_path,
        {
            "Work": {"projects/a/one.jsonl": _claude_turn("u1", "add tests")},
            "Copy": {
                "projects/a/one.jsonl": _claude_turn("u1", "add tests"),
                "history.jsonl": _history("add tests"),
            },
        },
    )
    assert prompts == [("Work", "s", "add tests", "human")]


def test_the_same_words_in_two_sessions_stay_two_prompts(tmp_path):
    later = {"timestamp": "2026-09-21T00:00:05Z"}
    prompts, _ = _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", "add tests"),
                "projects/a/two.jsonl": _claude_turn("u2", "add tests", "t", **later),
                # Without a time nothing shows that the line is a copy.
                "projects/a/three.jsonl": _claude_turn("u3", "add docs", timestamp=None),
                "projects/a/four.jsonl": _claude_turn("u3", "add docs", "t", timestamp=None),
            }
        },
    )
    assert len(prompts) == 4


def test_a_history_entry_settles_a_prompt_of_uncertain_authorship(tmp_path):
    attachment = [{"type": "image"}, {"type": "text", "text": "add tests"}]
    prompts, occurrences = _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", attachment),
                "history.jsonl": _history("add tests"),
            }
        },
    )
    assert prompts == [("Work", "s", "add tests", "human")]
    assert sorted(occurrences) == [
        ("duplicate", "same prompt as user within 60 seconds"),
        ("human", "mixed or nontext content; confirmed by record 2"),
    ]


def test_a_second_record_of_uncertain_authorship_confirms_nothing(tmp_path):
    session = "12345678-1234-1234-1234-123456789012"
    path = tmp_path / "codex" / "sessions" / f"rollout-a-{session}.jsonl"
    path.parent.mkdir(parents=True)
    text = "<image name=one> add tests"
    path.write_bytes(
        _line(
            {
                "type": "response_item",
                "timestamp": "2026-09-21T00:00:00Z",
                "payload": {"type": "message", "role": "user", "content": text},
            }
        )
        + _line(
            {
                "type": "event_msg",
                "timestamp": "2026-09-21T00:00:01Z",
                "payload": {"type": "user_message", "message": text},
            }
        )
    )
    store = Store(tmp_path / "capture.sqlite3")
    Collector(store).scan_once([Source("codex", "Codex", tmp_path / "codex", "test")])
    store.close()
    summary = derive(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")
    assert summary["prompts"] == [("uncertain", 1)]
    assert summary["occurrences"] == [("duplicate", 1), ("uncertain", 1)]


def test_the_transcript_is_the_primary_record_whatever_was_captured_first(tmp_path):
    session = "12345678-1234-1234-1234-123456789012"
    home = tmp_path / "codex"
    rollout = home / "sessions" / f"rollout-a-{session}.jsonl"
    rollout.parent.mkdir(parents=True)

    def record(kind, second, **payload):
        stamp = f"2026-09-21T00:00:{second:02}Z"
        return _line({"type": kind, "timestamp": stamp, "payload": payload})

    rollout.write_bytes(
        record("event_msg", 2, type="user_message", message="add tests")
        + record("response_item", 1, type="message", role="user", content="add tests")
    )
    history = home / "history.jsonl"
    history.write_bytes(_line({"session_id": session, "ts": 1789948800, "text": "add tests"}))
    store = Store(tmp_path / "capture.sqlite3")
    collector = Collector(store)
    source = Source("codex", "Codex", home, "test")
    collector.scan_file(source, history)
    collector.scan_file(source, rollout)
    store.close()
    derive(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")
    with sqlite3.connect(tmp_path / "corpus.sqlite3") as db:
        assert db.execute("SELECT primary_record_id FROM prompts").fetchall() == [(3,)]
        assert db.execute(
            "SELECT record_id,origin,decision,reason FROM occurrences ORDER BY record_id"
        ).fetchall() == [
            (1, "history", "duplicate", "same prompt as message within 60 seconds"),
            (2, "user_message", "duplicate", "same prompt as message within 60 seconds"),
            (3, "message", "human", "prompt-oriented source record"),
        ]


ATTACHMENT = [{"type": "image"}, {"type": "text", "text": "add tests"}]


def test_a_copied_home_confirms_a_prompt_whose_own_transcript_is_gone(tmp_path):
    work = {"history.jsonl": _history("add tests")}
    copy = {"projects/a/one.jsonl": _claude_turn("u1", ATTACHMENT), **work}
    prompt = ("Copy", "s", "add tests", "human")
    repeated = ("duplicate", "same prompt as user within 60 seconds")
    assert _derived_from(tmp_path / "work first", {"Work": work, "Copy": copy}) == (
        [prompt],
        [
            repeated,
            ("human", "mixed or nontext content; confirmed by record 1"),
            ("duplicate", "copy of record 1"),
        ],
    )
    assert _derived_from(tmp_path / "copy first", {"Copy": copy, "Work": work}) == (
        [prompt],
        [
            ("human", "mixed or nontext content; confirmed by record 2"),
            repeated,
            ("duplicate", "copy of record 2"),
        ],
    )


@pytest.mark.parametrize("order", [("Work", "Copy"), ("Copy", "Work")])
def test_a_typed_copy_stands_for_one_of_uncertain_authorship(tmp_path, order):
    homes = {
        "Work": {"projects/a/one.jsonl": _claude_turn("u1", ATTACHMENT)},
        "Copy": {"projects/a/one.jsonl": _claude_turn("u1", "add tests")},
    }
    prompts, occurrences = _derived_from(tmp_path, {name: homes[name] for name in order})
    assert prompts == [("Copy", "s", "add tests", "human")]
    typed = order.index("Copy") + 1
    assert sorted(occurrences) == [
        ("duplicate", f"copy of record {typed}"),
        ("human", "prompt-oriented source record"),
    ]


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize(
    ("typed", "history", "expected"),
    [
        # Each entry settles its own prompt.
        ([0, 30], [1, 31], [(0, "human"), (30, "human")]),
        # The closest prompt is settled, not the first one in reach.
        ([0, 30], [29], [(0, "uncertain"), (30, "human")]),
        # The closest pair is matched first, and leaves the other prompt to the other entry.
        ([0, 40], [25, 41], [(0, "human"), (40, "human")]),
        # Halfway between two prompts the earlier one is taken.
        ([0, 60], [30], [(0, "human"), (60, "uncertain")]),
        # A prompt has one history entry, so the other entry is a prompt of its own.
        ([10], [0, 20], [(10, "human"), (20, "human")]),
        ([0], [2, 1], [(0, "human"), (2, "human")]),
        # Messages that waited in a queue: the closest pair would leave one entry over.
        ([35, 65], [0, 30], [(35, "human"), (65, "human")]),
    ],
)
def test_each_history_entry_belongs_to_the_closest_prompt(
    tmp_path, typed, history, expected, newest_first
):
    start = 1789948800
    turns = [
        _claude_turn(
            f"u{second}", ATTACHMENT, timestamp=f"2026-09-21T00:{second // 60:02}:{second % 60:02}Z"
        )
        for second in sorted(typed, reverse=newest_first)
    ]
    entries = [
        _history("add tests", milliseconds=(start + second) * 1000)
        for second in sorted(history, reverse=newest_first)
    ]
    files = {"projects/a/one.jsonl": b"".join(turns), "history.jsonl": b"".join(entries)}
    _derived_from(tmp_path, {"Work": files})
    with sqlite3.connect(tmp_path / "corpus.sqlite3") as db:
        found = db.execute("SELECT timestamp,authorship FROM prompts").fetchall()
    assert sorted((_seconds(stamp) - start, authorship) for stamp, authorship in found) == expected


def _every(seconds, text="go", sessions="s"):
    return [(second, text, sessions) for second in seconds]


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize(
    ("entries", "typed", "expected"),
    [
        # Every entry moves on, so that the first one is not left over.
        (_every([0, 30]), _every([35, 65]), {0: 35, 30: 65}),
        (
            _every(range(0, 300, 30)),
            _every(range(35, 335, 30)),
            {n: n + 35 for n in range(0, 300, 30)},
        ),
        (_every([0, 10, 60]), _every([50, 65, 115]), {0: 50, 10: 65, 60: 115}),
        (_every([35, 65, 95]), _every([0, 30, 60]), {35: 0, 65: 30, 95: 60}),
        # Of equally many pairs the closest ones are taken together, not one by one.
        (_every([0, 30, 60]), _every([35, 65]), {30: 35, 60: 65}),
        (_every([20, 21]), _every([0, 22, 50]), {20: 0, 21: 22}),
        (_every([20, 45]), _every([0, 30, 44]), {20: 30, 45: 44}),
        (
            _every([48, 62, 140, 163, 189, 198]),
            _every([97, 120, 150, 182]),
            {62: 97, 140: 120, 163: 150, 189: 182},
        ),
        # A copy in a second session gives way to the entry that has only one session.
        ([(0, "go", "st"), (10, "go", "s")], [(5, "go", "s"), (55, "go", "t")], {0: 55, 10: 5}),
        # The text of an entry gives way to a placeholder where another prompt has it too.
        (
            [(26, "go", "s"), (100, "[Pasted text #1]", "s")],
            _every([0, 50]),
            {26: 0, 100: 50},
        ),
        # But no entry gives up its own text, even if that would make one more pair.
        (
            [(-30, "[Pasted text #2]", "s"), (20, "[Pasted text #1]", "s")],
            [(0, "[Pasted text #1]", "s"), (50, "go", "s")],
            {20: 0},
        ),
        (
            [(-10, "[Pasted text #2]", "s"), (50, "[Pasted text #1]", "s")],
            [(0, "[Pasted text #1]", "s"), (60, "go", "s")],
            {50: 0},
        ),
        # At equal times the text decides, and an entry that is already matched stays so.
        ([(10, "[Pasted text #2]", "s"), (10, "[Pasted text #1]", "s")], _every([0]), {10: 0}),
        (_every([0, 20]), _every([10]), {0: 10}),
        (_every([0]), _every([61]), {}),
        ([], _every([0]), {}),
    ],
)
def test_as_many_entries_as_possible_find_their_prompt(entries, typed, expected, newest_first):
    """Entries and prompts are given as time, text and sessions, the result by their times."""
    entries, typed = (sorted(rows, reverse=newest_first) for rows in (entries, typed))
    turns = [
        Turn(
            text,
            when,
            [
                Candidate(10 * number + place, "p", "claude", session, "history", None, None, text)
                for place, session in enumerate(sessions)
            ],
        )
        for number, (when, text, sessions) in enumerate(entries)
    ]
    prompts = {}
    for number, (when, text, sessions) in enumerate(typed):
        for session in sessions:
            place = ("p", session, when // 60)
            prompts.setdefault(place, []).append(Prompt(number, "user", when, text))
    matched = _matches(turns, prompts)
    assert {entries[record // 10][0]: prompt.when for record, prompt in matched.items()} == expected
    assert len(matched) == len(expected)


def test_an_entry_without_a_time_matches_nothing():
    entry = Candidate(1, "p", "claude", "s", "history", None, None, "go")
    prompts = {("p", "s", 0): [Prompt(1, "user", 0, "go")]}
    assert _matches([Turn("go", None, [entry])], prompts) == {}


@pytest.mark.parametrize(
    ("entry", "text", "expected"),
    [
        # Forty lines have 39 line breaks, and one more if the last line ends with one.
        ("fix this: [Pasted text #1 +40 lines]", "fix this: " + "x\n" * 38 + "x", False),
        ("fix this: [Pasted text #1 +40 lines]", "fix this: " + "x\n" * 39 + "x", True),
        ("fix this: [Pasted text #1 +40 lines]", "fix this: " + "x\n" * 40, True),
        ("fix this: [Pasted text #1 +40 lines]", "fix this: " + "x\n" * 41, True),
        ("fix this: [Pasted text #1 +40 lines]", "fix this: " + "x\n" * 42, False),
        ("[Pasted text #1 +1 line] fix this", "one\ntwo fix this", True),
        # The line breaks that were typed are not part of the pasted text.
        ("a\nb\n[Pasted text #1 +3 lines]\nc", "a\nb\none\ntwo\nthree\nc", True),
        ("a\nb\n[Pasted text #1 +3 lines]\nc", "a\nb\none\ntwo\nc", False),
        ("a\nb\n[Pasted text #1 +1 lines]\nc", "a\nb\none\ntwo\nthree\nfour\nc", False),
        # Every form of line break counts once.
        ("[Pasted text #1 +4 lines]", "a\r\nb\rc\nd", True),
        ("[Pasted text #1 +2 lines]", "a\r\nb\r\nc\r\nd", True),
        ("[Pasted text #1 +1 lines]", "a\r\nb\r\nc\r\nd", False),
        # Several pasted texts are compared together, each with a difference of one line.
        ("[Pasted text #1 +5 lines] [Pasted text #2 +2 lines]", "a\nb\nc\nd\ne \nf", True),
        ("[Pasted text #1 +5 lines] [Pasted text #2 +2 lines]", "a\nb\nc\nd\ne f", False),
        ("[Pasted text #1 +1 lines] [Pasted text #2 +1 lines]", "a\nb\nc\nd\n e", True),
        ("[Pasted text #1 +1 lines] [Pasted text #2 +1 lines]", "a\nb\nc\nd\n e\n", False),
        # Without a count the text may have any number of lines.
        ("[Pasted text #12]", "anything", True),
        ("[Pasted text #12]", "one\ntwo\nthree\nfour", True),
        ("a [Pasted text #1] b [Pasted text #2 +1 lines] c", "a one b two\nthree c", True),
        ("[Pasted text #1] [Pasted text #2 +1 lines]", "a\nb\nc\nd\ne f", True),
        ("[Pasted text #1] [Pasted text #2 +3 lines]", "a\nb c", False),
        ("[Pasted text #1 +" + "9" * 5000 + " lines]", "one", False),
        ("ab[Pasted text #1]cd", "abcd", True),
        ("ab[Pasted text #1]bc", "abc", False),
        ("fix this: [Pasted text #1]", "fix that: one", False),
        ("[Pasted text #1] fix this", "one fix that", False),
        ("a [Pasted text #1] b [Pasted text #2] c", "a one two c", False),
        # Each part needs its own place, in the order of the entry.
        ("[Pasted text #1]x[Pasted text #2]y[Pasted text #3]", "one y two x three", False),
        ("[Pasted text #1]x[Pasted text #2]x[Pasted text #3]", "one x two", False),
        ("x[Pasted text #1]x[Pasted text #2]", "x one", False),
        ("[Pasted text #1]x[Pasted text #2]x", "one x", False),
        ("add tests", "add tests to this", False),
    ],
)
def test_a_placeholder_stands_for_any_pasted_text(entry, text, expected):
    assert _stands_for(entry, text) is expected


def test_a_history_entry_with_collapsed_pasted_text_is_the_same_prompt(tmp_path):
    pasted = [{"type": "image"}, {"type": "text", "text": "fix this: one\ntwo"}]
    assert _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", pasted),
                "history.jsonl": _history("fix this: [Pasted text #1 +1 lines]"),
            }
        },
    ) == (
        [("Work", "s", "fix this: one\ntwo", "human")],
        [
            ("human", "mixed or nontext content; confirmed by record 2"),
            ("duplicate", "same prompt as user within 60 seconds"),
        ],
    )


EXPANSION = "<command-message>review</command-message>"


def test_a_placeholder_does_not_match_a_text_of_another_length(tmp_path):
    start = 1789948800000
    later = {"timestamp": "2026-09-21T00:01:35Z"}
    typed = ("human", "prompt-oriented source record")
    assert _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", EXPANSION)
                + _claude_turn("u2", "one\ntwo\nthree", **later),
                "history.jsonl": _history("/review", milliseconds=start)
                + _history("[Pasted text #1 +2 lines]", milliseconds=start + 2000),
            }
        },
    ) == (
        [
            ("Work", "s", EXPANSION, "uncertain"),
            ("Work", "s", "one\ntwo\nthree", "human"),
            ("Work", "s", "/review", "human"),
            ("Work", "s", "[Pasted text #1 +2 lines]", "human"),
        ],
        [("uncertain", "command expansion or attachment"), typed, typed, typed],
    )


@pytest.mark.parametrize(
    ("entry", "confirmed"),
    [
        ("[Pasted text #1 +1 lines]", False),
        ("[Pasted text #1]\n[Pasted text #2]", False),
        ("[Pasted text #1 +1 lines]\nadd tests", True),
    ],
)
def test_a_placeholder_alone_does_not_show_who_wrote_a_text(tmp_path, entry, confirmed):
    text = f"{EXPANSION}\nadd tests"
    prompts, occurrences = _derived_from(
        tmp_path,
        {
            "Work": {
                # The pasted text itself is excluded, so the entry can only find the other one.
                "projects/a/one.jsonl": _claude_turn("u1", text)
                + _claude_turn("u2", "# AGENTS.md instructions\nadd tests"),
                "history.jsonl": _history(entry),
            }
        },
    )
    assert prompts == [("Work", "s", text, "human" if confirmed else "uncertain")]
    reason = "command expansion or attachment"
    assert occurrences == [
        ("human", f"{reason}; confirmed by record 3") if confirmed else ("uncertain", reason),
        ("excluded", "generated context or notification"),
        ("duplicate", "same prompt as user within 60 seconds"),
    ]


def test_the_same_placeholder_in_both_records_confirms_a_prompt(tmp_path):
    entry = "[Pasted text #1 +5 lines]"
    attachment = [{"type": "image"}, {"type": "text", "text": entry}]
    assert _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", attachment),
                "history.jsonl": _history(entry),
            }
        },
    ) == (
        [("Work", "s", entry, "human")],
        [
            ("human", "mixed or nontext content; confirmed by record 2"),
            ("duplicate", "same prompt as user within 60 seconds"),
        ],
    )


def test_a_placeholder_leaves_a_prompt_to_the_entry_with_its_text(tmp_path):
    later = {"timestamp": "2026-09-21T00:00:09Z"}
    typed = ("human", "prompt-oriented source record")
    repeated = ("duplicate", "same prompt as user within 60 seconds")
    assert _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", "add tests")
                + _claude_turn("u2", "one\ntwo", **later),
                # The placeholder is closer to the first prompt than the entry that repeats it.
                "history.jsonl": _history("[Pasted text #1 +1 lines]")
                + _history("add tests", milliseconds=1789948802000),
            }
        },
    ) == (
        [("Work", "s", "add tests", "human"), ("Work", "s", "one\ntwo", "human")],
        [typed, typed, repeated, repeated],
    )


@pytest.mark.parametrize(
    ("session", "seconds", "prompts"), [("s", 60, 1), ("s", 61, 2), ("other", 0, 2)]
)
def test_a_placeholder_reaches_only_its_own_session_and_minute(tmp_path, session, seconds, prompts):
    entry = _history("[Pasted text #1]", session, 1789948800000 + seconds * 1000)
    found, _ = _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", "one"),
                "history.jsonl": entry,
            }
        },
    )
    assert len(found) == prompts


def test_only_the_history_collapses_pasted_text(tmp_path):
    session = "12345678-1234-1234-1234-123456789012"
    path = tmp_path / "codex" / "sessions" / f"rollout-a-{session}.jsonl"
    path.parent.mkdir(parents=True)
    message = {"type": "message", "role": "user", "content": "add tests"}
    event = {"type": "user_message", "message": "[Pasted text #1]"}
    stamp = "2026-09-21T00:00:00Z"
    path.write_bytes(
        _line({"type": "response_item", "timestamp": stamp, "payload": message})
        + _line({"type": "event_msg", "timestamp": stamp, "payload": event})
    )
    store = Store(tmp_path / "capture.sqlite3")
    Collector(store).scan_once([Source("codex", "Codex", tmp_path / "codex", "test")])
    store.close()
    assert derive(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")["prompts"] == [
        ("human", 2)
    ]


@pytest.mark.parametrize(("seconds", "prompts"), [(60, 1), (61, 2)])
def test_a_history_entry_belongs_to_a_prompt_up_to_a_minute_away(tmp_path, seconds, prompts):
    found, _ = _derived_from(
        tmp_path,
        {
            "Work": {
                "projects/a/one.jsonl": _claude_turn("u1", "add tests"),
                "history.jsonl": _history("add tests", milliseconds=1789948800000 + seconds * 1000),
            }
        },
    )
    assert len(found) == prompts


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("1789948800", 1789948800),
        ("1789948800500", 1789948800.5),
        ("1000000000000", 10**12),
        ("2026-09-21T00:00:00Z", 1789948800),
        ("2026-09-21T02:00:00+02:00", 1789948800),
        ("yesterday", None),
        ("", None),
        (None, None),
    ],
)
def test_times_are_read_in_every_recorded_form(value, seconds):
    assert _seconds(value) == seconds


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"promptSource": "system"}, "excluded"),
        ({"promptSource": "sdk"}, "excluded"),
        ({"message": {"content": [{"type": "text", "text": "x"}]}}, "human"),
        ({"message": {"content": ["x"]}}, "uncertain"),
        ({"message": {"content": [{"type": "text"}, {"type": "image"}]}}, "uncertain"),
    ],
)
def test_the_stored_record_decides_the_authorship(record, expected):
    candidate = Candidate(1, "p", "claude", "s", "user", None, None, "x")
    assert _decision(candidate, json.dumps(record).encode())[0] == expected


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        ({"promptSource": {"type": "sdk"}}, ("uncertain", "unknown form of prompt source")),
        ({"promptSource": ["sdk"]}, ("uncertain", "unknown form of prompt source")),
        ({"promptSource": ["sdk"], "isMeta": True}, ("excluded", "generated metadata")),
        ({"promptSource": None}, ("human", "prompt-oriented source record")),
        ({"promptSource": "typed"}, ("human", "prompt-oriented source record")),
    ],
)
def test_an_unknown_form_of_prompt_source_leaves_the_authorship_open(record, expected):
    candidate = Candidate(1, "p", "claude", "s", "user", None, None, "x")
    assert _decision(candidate, json.dumps(record).encode()) == expected


def test_leading_blank_lines_do_not_hide_generated_context():
    candidate = Candidate(1, "p", "codex", "s", "message", None, None, "\n <environment_context>")
    assert _decision(candidate, None)[0] == "excluded"


def test_an_output_directory_is_created_for_the_owner_only(tmp_path):
    source_path, _ = _capture_with(tmp_path, ["add tests"])
    before = os.umask(0)
    try:
        derive(source_path, tmp_path / "out" / "deep" / "corpus.sqlite3")
    finally:
        os.umask(before)
    assert (tmp_path / "out" / "deep").stat().st_mode & 0o777 == 0o700


def test_an_unusable_header_does_not_hide_the_later_ones(tmp_path):
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    headers = [
        b"{broken\n",
        _line({"type": "other"}),
        _line({"type": "session_meta", "payload": {"cwd": "/x"}}),
        _line({"type": "session_meta", "payload": "text"}),
    ]
    store = Store(tmp_path / "capture.sqlite3")
    collector = Collector(store)
    source = Source("codex", "Codex", home, "test")
    turn = {"type": "message", "role": "user", "content": "run it"}
    for number in range(6):
        session = f"12345678-1234-1234-1234-12345678901{number}"
        origin = "exec" if number == 4 else "cli"
        header = (
            headers[number]
            if number < 4
            else _line({"type": "session_meta", "payload": {"id": session, "source": origin}})
        )
        path = home / "sessions" / f"rollout-{number}-{session}.jsonl"
        stamp = f"2026-09-21T00:0{number}:00Z"
        path.write_bytes(
            header + _line({"type": "response_item", "timestamp": stamp, "payload": turn})
        )
        collector.scan_file(source, path)
    store.close()
    summary = derive(tmp_path / "capture.sqlite3", tmp_path / "corpus.sqlite3")
    assert summary == {
        "watermark": 12,
        "parser_version": PARSER_VERSION,
        "carried_decisions": 0,
        "occurrences": [("excluded", 1), ("human", 5)],
        "prompts": [("human", 5)],
    }


def _tagged(pasted, name="a1"):
    return f'\n\n<pasted_content id="{name}">\n{pasted}\n</pasted_content id="{name}">\n'


@pytest.mark.parametrize(
    ("entry", "text", "matches"),
    [
        ("fix [Pasted text #1 +2 lines]", "fix " + _tagged("a\nb\nc"), True),
        ("fix [Pasted text #1 +3 lines]", "fix " + _tagged("a\nb\nc"), True),
        ("fix [Pasted text #1 +1 lines]", "fix " + _tagged("a\nb\nc"), True),
        ("fix [Pasted text #1 +4 lines]", "fix " + _tagged("a\nb\nc"), False),
        ("fix [Pasted text #1 +5 lines]", "fix " + _tagged("a\nb\nc\nd\ne\nf\ng\nh"), False),
        ("[Pasted text #1 +1 lines]", _tagged("a\nb"), True),
        (
            "x[Pasted text #1 +2 lines]y[Pasted text #2 +1 lines]z",
            "x" + _tagged("a\nb\nc") + "y" + _tagged("d\ne", "b2") + "z",
            True,
        ),
        (
            "x[Pasted text #1 +2 lines]y[Pasted text #2 +6 lines]z",
            "x" + _tagged("a\nb\nc") + "y" + _tagged("d\ne", "b2") + "z",
            False,
        ),
    ],
)
def test_the_tags_around_pasted_text_do_not_count_as_its_lines(entry, text, matches):
    assert _stands_for(entry, text) is matches
