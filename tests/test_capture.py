import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from recurrence_ranger.capture import Collector, ScanResult
from recurrence_ranger.cli import _verify
from recurrence_ranger.corpus import derive
from recurrence_ranger.normalize import parse_record
from recurrence_ranger.sources import Source, discover
from recurrence_ranger.store import Store


def line(record):
    return json.dumps(record).encode() + b"\n"


def claude_message(text, uuid="one"):
    return {
        "type": "user",
        "sessionId": "session",
        "uuid": uuid,
        "timestamp": "2026-09-21T00:00:00Z",
        "cwd": "/project",
        "message": {"role": "user", "content": text},
    }


def setup(tmp_path):
    home = tmp_path / "claude"
    path = home / "projects" / "project" / "session.jsonl"
    path.parent.mkdir(parents=True)
    source = Source("claude", "Claude", home, "test")
    store = Store(tmp_path / "db.sqlite3")
    return source, path, store, Collector(store)


def test_capture_restart_and_distinct_identical_turns(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("same", "one")) + line(claude_message("same", "two")))
    assert collector.scan_file(source, path).records == 2
    store.close()
    store = Store(tmp_path / "db.sqlite3")
    collector = Collector(store)
    assert collector.scan_file(source, path).records == 0
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0] == 2
    assert store.db.execute("SELECT COUNT(*) FROM messages WHERE text='same'").fetchone()[0] == 2
    authorship = store.db.execute("SELECT DISTINCT authorship FROM messages").fetchone()[0]
    assert authorship == "unclassified"
    store.close()


def test_partial_tail_reconciled_and_abandoned_on_replacement(tmp_path):
    source, path, store, collector = setup(tmp_path)
    complete = line(claude_message("first"))
    fragment = line(claude_message("second", "two"))
    path.write_bytes(complete + fragment[:12])
    first = collector.scan_file(source, path)
    assert (first.records, first.pending) == (1, 1)
    assert store.db.execute("SELECT checkpoint FROM generations").fetchone()[0] == len(complete)
    with path.open("ab") as handle:
        handle.write(fragment[12:])
    assert collector.scan_file(source, path).records == 1
    assert store.db.execute("SELECT status FROM pending_fragments").fetchall() == []
    path.write_bytes(complete + b'{"unfinished":')
    collector.scan_file(source, path)
    path.unlink()
    path.write_bytes(line(claude_message("replacement", "three")))
    collector.scan_file(source, path)
    assert store.db.execute("SELECT COUNT(*) FROM generations").fetchone()[0] >= 2
    assert store.db.execute("SELECT status FROM pending_fragments").fetchone()[0] == "abandoned"
    store.close()


def test_malformed_is_retained_and_write_failure_does_not_advance(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(b"not json\n")
    assert collector.scan_file(source, path).records == 1
    assert store.db.execute("SELECT parse_status FROM raw_records").fetchone()[0] == "malformed"
    checkpoint = store.db.execute("SELECT checkpoint FROM generations").fetchone()[0]
    store.db.execute("""CREATE TRIGGER reject_new_record BEFORE INSERT ON raw_records
                        BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END""")
    with path.open("ab") as handle:
        handle.write(line(claude_message("later")))
    assert collector.scan_file(source, path).errors == 1
    assert store.db.execute("SELECT checkpoint FROM generations").fetchone()[0] == checkpoint
    store.db.execute("DROP TRIGGER reject_new_record")
    assert collector.scan_file(source, path).records == 1
    store.close()


def test_codex_message_and_unknown_record(tmp_path):
    home = tmp_path / "codex"
    path = (
        home / "sessions" / "rollout-2026-09-21T00-00-00-12345678-1234-1234-1234-123456789012.jsonl"
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(
        line(
            {
                "type": "session_meta",
                "payload": {"id": "12345678-1234-1234-1234-123456789012", "cwd": "/repo"},
            }
        )
        + line({"type": "event_msg", "payload": {"type": "user_message", "message": "earlier"}})
        + line(
            {
                "type": "response_item",
                "timestamp": "now",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                },
            }
        )
        + line({"type": "future_event", "payload": {"value": 1}})
    )
    store = Store(tmp_path / "db.sqlite3")
    source = Source("codex", "Codex", home, "test")
    assert Collector(store).scan_once([source]).records == 4
    assert store.db.execute("SELECT text,role FROM messages WHERE kind='message'").fetchone() == (
        "hello",
        "user",
    )
    assert store.db.execute("SELECT project FROM sessions").fetchone() == ("/repo",)
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0] == 4
    store.close()


def test_live_file_receives_time_during_backfill(tmp_path):
    source, live, store, collector = setup(tmp_path)
    live.write_bytes(line(claude_message("live")))
    old_dir = source.home / "projects" / "old"
    old_dir.mkdir()
    for index in range(5):
        path = old_dir / f"{index}.jsonl"
        path.write_bytes(line(claude_message(str(index), str(index))))
        os.utime(path, (1, 1))
    result = collector.scan_once([source], max_files=2)
    assert result.records == 2
    assert store.db.execute("SELECT COUNT(*) FROM messages WHERE text='live'").fetchone()[0] == 1
    for _ in range(5):
        collector.scan_once([source], max_files=2)
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0] == 6
    store.close()


def test_an_empty_file_is_tracked_without_records(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(b"")
    result = collector.scan_file(source, path)
    assert (result.records, result.pending, result.errors) == (0, 0, 0)
    assert store.db.execute("SELECT checkpoint,fingerprint FROM generations").fetchone() == (0, "")
    store.close()


def test_a_rewritten_prefix_starts_a_new_generation(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("original", "one")))
    assert collector.scan_file(source, path).records == 1
    rewritten = line(claude_message("changed!", "one"))
    assert len(rewritten) == len(line(claude_message("original", "one")))
    path.write_bytes(rewritten)
    assert collector.scan_file(source, path).records == 1
    assert store.db.execute("SELECT reason FROM generations ORDER BY number").fetchall() == [
        ("first observation",),
        ("committed prefix changed",),
    ]
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0] == 2
    store.close()


def test_an_oversized_record_is_reported_without_advancing(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    monkeypatch.setattr("recurrence_ranger.capture.MAX_RECORD_BYTES", 32)
    path.write_bytes(line(claude_message("far too long for the reduced record limit")))
    assert collector.scan_file(source, path).errors == 1
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone() == (0,)
    assert store.db.execute("SELECT checkpoint FROM generations").fetchone() == (0,)
    detail = store.db.execute("SELECT stage,detail FROM errors").fetchone()
    assert detail[0] == "capture"
    assert "exceeds 32 bytes" in detail[1]
    monkeypatch.undo()
    assert collector.scan_file(source, path).records == 1
    store.close()


def test_a_byte_budget_splits_one_file_across_scans(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first", "one")) + line(claude_message("second", "two")))
    assert collector.scan_file(source, path, budget=1).records == 1
    assert collector.scan_file(source, path, budget=1).records == 1
    assert collector.scan_file(source, path, budget=1).records == 0
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0] == 2
    store.close()


def test_a_partly_captured_file_is_selected_again(tmp_path):
    source, path, store, _ = setup(tmp_path)
    collector = Collector(store, file_budget=1)
    path.write_bytes(line(claude_message("first", "one")) + line(claude_message("second", "two")))
    assert collector.scan_once([source]).records == 1
    assert collector.scan_once([source]).records == 1
    assert collector.scan_once([source]).records == 0
    store.close()


def test_a_stale_checkpoint_does_not_duplicate_records(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first", "one")) + line(claude_message("second", "two")))
    assert collector.scan_file(source, path).records == 2
    with store.db:
        store.db.execute("UPDATE generations SET checkpoint=0,fingerprint=''")
    result = collector.scan_file(source, path)
    assert (result.records, result.errors) == (0, 0)
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0] == 2
    assert store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
    store.close()


def test_a_failure_to_record_a_failure_still_reports_the_error(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    store.db.execute("""CREATE TRIGGER reject_record BEFORE INSERT ON raw_records
                        BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END""")
    store.db.execute("""CREATE TRIGGER reject_error BEFORE INSERT ON errors
                        BEGIN SELECT RAISE(ABORT, 'simulated error table failure'); END""")
    assert collector.scan_file(source, path).errors == 1
    assert store.db.execute("SELECT COUNT(*) FROM errors").fetchone()[0] == 0
    store.close()


def test_one_open_error_is_not_recorded_twice(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    store.db.execute("""CREATE TRIGGER reject_record BEFORE INSERT ON raw_records
                        BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END""")
    assert collector.scan_file(source, path).errors == 1
    assert collector.scan_file(source, path).errors == 1
    assert store.db.execute("SELECT COUNT(*) FROM errors").fetchone()[0] == 1
    store.db.execute("DROP TRIGGER reject_record")
    assert collector.scan_file(source, path).records == 1
    assert store.db.execute("SELECT COUNT(*) FROM errors WHERE resolved_at IS NULL").fetchone() == (
        0,
    )
    store.close()


def test_an_unreadable_path_is_reported_during_a_scan(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    (path.parent / "dangling.jsonl").symlink_to(tmp_path / "gone.jsonl")
    result = collector.scan_once([source])
    assert (result.records, result.errors) == (1, 1)
    assert store.db.execute("SELECT stage FROM errors").fetchone() == ("stat",)
    store.close()


def test_a_deleted_file_is_marked_missing_and_its_tail_abandoned(tmp_path):
    source, path, store, collector = setup(tmp_path)
    complete = line(claude_message("first"))
    path.write_bytes(complete + b'{"unfinished":')
    assert collector.scan_once([source]).pending == 1
    path.unlink()
    collector.scan_once([source])
    assert store.db.execute("SELECT missing FROM files").fetchone() == (1,)
    assert store.db.execute("SELECT status FROM pending_fragments").fetchone() == ("abandoned",)
    collector.scan_once([source])
    assert store.db.execute("SELECT COUNT(*) FROM files WHERE missing=1").fetchone() == (1,)
    store.close()


def test_a_file_row_without_a_generation_is_marked_missing(tmp_path):
    """A crash can leave a file row behind before any generation was committed."""
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    collector.scan_once([source])
    with store.db:
        store.db.execute(
            "INSERT INTO files(source_id,path,last_seen) VALUES (?,?,?)",
            (source.id, str(path.parent / "vanished.jsonl"), "now"),
        )
    collector.scan_once([source])
    assert store.db.execute(
        "SELECT missing FROM files WHERE path LIKE '%vanished.jsonl'"
    ).fetchone() == (1,)
    assert store.db.execute("SELECT COUNT(*) FROM pending_fragments").fetchone() == (0,)
    store.close()


def test_a_record_nested_too_deeply_does_not_stop_capture(tmp_path):
    source, path, store, collector = setup(tmp_path)
    deep = b"[" * 1_000_000 + b"]" * 1_000_000 + b"\n"
    path.write_bytes(deep + line(claude_message("after it")))
    result = collector.scan_once([source])
    assert (result.records, result.errors) == (2, 0)
    assert store.db.execute(
        "SELECT parse_status FROM raw_records ORDER BY start_offset"
    ).fetchall() == [("malformed",), ("parsed",)]
    assert store.db.execute("SELECT text FROM messages").fetchall() == [("after it",)]


def test_a_session_gains_its_project_from_a_later_message_in_the_same_scan(tmp_path):
    source, path, store, collector = setup(tmp_path)
    first = claude_message("no directory yet", "one")
    del first["cwd"]
    third = claude_message("again without", "three")
    del third["cwd"]
    path.write_bytes(line(first) + line(claude_message("with directory", "two")) + line(third))
    assert collector.scan_file(source, path).records == 3
    assert store.db.execute("SELECT source_session_id,project FROM sessions").fetchall() == [
        ("session", "/project")
    ]
    assert store.db.execute(
        "SELECT COUNT(DISTINCT session_id),COUNT(*) FROM messages"
    ).fetchone() == (1, 3)
    assert (
        len({captured for (captured,) in store.db.execute("SELECT captured_at FROM raw_records")})
        == 1
    )


def test_an_undecodable_value_does_not_block_the_records_around_it(tmp_path):
    source, path, store, collector = setup(tmp_path)
    cut = b'{"type":"user","sessionId":"s","message":{"role":"user","content":"cut \\ud83d"}}\n'
    huge = b'{"type":"user","number":' + b"9" * 5000 + b"}\n"
    path.write_bytes(
        line(claude_message("before", "one")) + cut + huge + line(claude_message("after", "two"))
    )
    result = collector.scan_once([source])
    assert (result.records, result.errors) == (4, 0)
    assert store.db.execute("SELECT text FROM messages ORDER BY record_id").fetchall() == [
        ("before",),
        ("cut \\ud83d",),
        ("after",),
    ]
    assert store.db.execute(
        "SELECT parse_status FROM raw_records ORDER BY start_offset"
    ).fetchall() == [("parsed",), ("parsed",), ("malformed",), ("parsed",)]
    assert store.db.execute("SELECT data FROM raw_records WHERE id=2").fetchone() == (cut,)
    store.close()


def test_a_file_name_that_is_not_text_is_captured_under_an_escaped_name(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    unnamed = path.parent / "bad\udcff.jsonl"
    unnamed.write_bytes(line(claude_message("second", "two")))
    result = collector.scan_once([source])
    assert (result.records, result.errors) == (2, 0)
    assert store.db.execute(
        "SELECT f.path,a.path,m.text FROM files f JOIN file_aliases a ON a.file_id=f.id "
        "JOIN generations g ON g.file_id=f.id JOIN raw_records r ON r.generation_id=g.id "
        "JOIN messages m ON m.record_id=r.id ORDER BY f.path"
    ).fetchall() == [
        (f"{path.parent}/bad\\xff.jsonl", f"{path.parent}/bad\\xff.jsonl", "second"),
        (str(path), str(path), "first"),
    ]
    assert collector.scan_once([source]) == ScanResult()
    store.close()


def test_a_home_that_is_not_valid_text_is_captured_beside_the_others(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    for name in (".claude", ".claude-old\udcff"):
        path = tmp_path / name / "projects" / "p" / "session.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(line(claude_message(name.encode(errors="replace").decode())))
    (tmp_path / ".claude-link\udcff").symlink_to(tmp_path / ".claude")
    rollout = tmp_path / ".codex-old\udcff" / "sessions" / "rollout-1.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_bytes(
        line({"type": "session_meta", "payload": {"cwd": "/repo"}})
        + line({"type": "event_msg", "payload": {"type": "user_message", "message": "codex"}})
    )
    store = Store(tmp_path / "db.sqlite3")
    collector = Collector(store)
    result = collector.scan_once(discover(home=tmp_path))
    assert (result.files, result.records, result.errors) == (3, 4, 0)
    assert store.db.execute("SELECT id,label,home FROM sources ORDER BY id").fetchall() == [
        (f"claude:{tmp_path}/.claude", "claude", f"{tmp_path}/.claude"),
        (f"claude:{tmp_path}/.claude-old\\xff", "claude-old\\xff", f"{tmp_path}/.claude-old\\xff"),
        (f"codex:{tmp_path}/.codex", "codex", f"{tmp_path}/.codex"),
        (f"codex:{tmp_path}/.codex-old\\xff", "codex-old\\xff", f"{tmp_path}/.codex-old\\xff"),
    ]
    assert store.db.execute("SELECT path,origin FROM source_aliases ORDER BY path").fetchall() == [
        (f"{tmp_path}/.claude", "default"),
        (f"{tmp_path}/.claude-link\\xff", "discovered alias"),
        (f"{tmp_path}/.claude-old\\xff", "home scan"),
        (f"{tmp_path}/.codex", "default"),
        (f"{tmp_path}/.codex-old\\xff", "home scan"),
    ]
    stored_rollout = f"{tmp_path}/.codex-old\\xff/sessions/rollout-1.jsonl"
    assert store.db.execute("SELECT path,missing FROM files ORDER BY path").fetchall() == [
        (f"{tmp_path}/.claude-old\\xff/projects/p/session.jsonl", 0),
        (f"{tmp_path}/.claude/projects/p/session.jsonl", 0),
        (stored_rollout, 0),
    ]
    assert store.db.execute(
        "SELECT source_session_id,project FROM sessions ORDER BY source_session_id"
    ).fetchall() == [(stored_rollout, "/repo"), ("session", "/project"), ("session", "/project")]
    # The next cycle recognizes every file again.
    assert collector.scan_once(discover(home=tmp_path)) == ScanResult()
    assert store.db.execute("SELECT DISTINCT missing FROM files").fetchall() == [(0,)]
    store.close()


def test_a_failure_below_a_home_that_is_not_valid_text_is_resolved(tmp_path):
    home = tmp_path / "old\udcff"
    path = home / "projects" / "p" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(line(claude_message("first")))
    source = Source("claude", "Claude", home, "test")
    store = Store(tmp_path / "db.sqlite3")
    collector = Collector(store)
    path.chmod(0)
    assert collector.scan_file(source, path) == ScanResult(files=1, errors=1)
    path.chmod(0o600)
    assert collector.scan_file(source, path).records == 1
    assert store.db.execute(
        "SELECT source_id,path,stage,resolved_at IS NOT NULL FROM errors"
    ).fetchall() == [
        (
            f"claude:{tmp_path}/old\\xff",
            f"{tmp_path}/old\\xff/projects/p/session.jsonl",
            "capture",
            1,
        )
    ]
    store.close()


def test_a_rolled_back_scan_reports_no_progress(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("good", "one")) + line(claude_message("bad", "two")))

    def parse_until_the_disk_is_full(tool, path, raw):
        if b"bad" in raw:
            raise sqlite3.OperationalError("database or disk is full")
        return parse_record(tool, path, raw)

    monkeypatch.setattr("recurrence_ranger.capture.parse_record", parse_until_the_disk_is_full)
    assert collector.scan_file(source, path) == ScanResult(files=1, errors=1)
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone() == (0,)
    store.close()


def test_records_before_an_oversized_one_are_kept(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    good = line(claude_message("good", "one"))
    path.write_bytes(good + line(claude_message("x" * 900, "two")))
    monkeypatch.setattr("recurrence_ranger.capture.MAX_RECORD_BYTES", 500)
    expected = ScanResult(files=1, records=1, bytes=len(good), errors=1)
    assert collector.scan_file(source, path) == expected
    # Another scan makes no progress and keeps the one error open instead of adding another.
    assert collector.scan_file(source, path) == ScanResult(files=1, errors=1)
    assert store.db.execute("SELECT checkpoint FROM generations").fetchone() == (len(good),)
    assert _errors(store) == [("capture", f"record exceeds 500 bytes at {len(good)}", False)]
    store.close()


def _errors(store):
    return [
        (stage, detail, resolved is not None)
        for stage, detail, resolved in store.db.execute(
            "SELECT stage,detail,resolved_at FROM errors ORDER BY id"
        )
    ]


def test_files_below_an_unreadable_directory_are_not_taken_for_deleted(tmp_path):
    source, path, store, collector = setup(tmp_path)
    whole = line(claude_message("first"))
    path.write_bytes(whole + b'{"half":')
    collector.scan_once([source])
    path.parent.chmod(0)
    try:
        assert collector.scan_once([source]).errors == 1
        # A failure that lasts is one error, not one for every cycle.
        assert collector.scan_once([source]).errors == 1
    finally:
        path.parent.chmod(0o700)
    assert store.db.execute("SELECT missing FROM files").fetchone() == (0,)
    assert store.db.execute("SELECT status FROM pending_fragments").fetchone() == ("pending",)
    [(stage, detail, resolved)] = _errors(store)
    assert (stage, resolved) == ("walk", False)
    assert "Permission denied" in detail
    assert collector.scan_once([source]).errors == 0
    assert [resolved for _, _, resolved in _errors(store)] == [True]
    store.close()


def test_a_completed_tail_of_a_file_that_came_back_is_not_kept_as_abandoned(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(b'{"half":')
    collector.scan_once([source])
    away = tmp_path / "away.jsonl"
    path.rename(away)
    collector.scan_once([source])
    assert store.db.execute("SELECT status FROM pending_fragments").fetchone() == ("abandoned",)
    away.rename(path)
    path.write_bytes(b'{"half":1}\n')
    collector.scan_once([source])
    assert store.db.execute("SELECT COUNT(*) FROM generations").fetchone() == (1,)
    assert store.db.execute("SELECT COUNT(*) FROM raw_records").fetchone() == (1,)
    assert store.db.execute("SELECT COUNT(*) FROM pending_fragments").fetchone() == (0,)
    store.close()


def _fragments(store):
    return store.db.execute(
        "SELECT generation_id,start_offset,data,status FROM pending_fragments"
    ).fetchall()


def test_a_tail_that_was_cut_off_is_kept_as_abandoned(tmp_path):
    source, path, store, collector = setup(tmp_path)
    whole = line({"n": 1})
    path.write_bytes(whole + b'{"half"')
    assert collector.scan_once([source]).pending == 1
    assert _fragments(store) == [(1, len(whole), b'{"half"', "pending")]
    # The file ends exactly at the checkpoint now.
    path.write_bytes(whole)
    assert collector.scan_once([source]) == ScanResult(files=1, needed=1)
    assert _fragments(store) == [(1, len(whole), b'{"half"', "abandoned")]
    assert collector.scan_once([source]) == ScanResult()
    # A later record at the same place is another one and does not complete it.
    path.write_bytes(whole + line({"n": 2}))
    assert collector.scan_once([source]).records == 1
    assert _fragments(store) == [(1, len(whole), b'{"half"', "abandoned")]
    assert store.db.execute("SELECT number,reason FROM generations").fetchall() == [
        (1, "first observation")
    ]
    store.close()


def test_a_tail_that_was_written_over_between_two_scans_is_abandoned(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(b'{"half"')
    collector.scan_file(source, path)
    path.write_bytes(line({"n": 1}) + line({"n": 2}))
    # Also when the byte budget ends the scan before the end of the file.
    assert collector.scan_file(source, path, budget=1).records == 1
    assert _fragments(store) == [(1, 0, b'{"half"', "abandoned")]
    store.close()


def _generations(store):
    return store.db.execute("SELECT number,checkpoint,reason FROM generations").fetchall()


@pytest.mark.parametrize("seen_cut_off", [True, False])
@pytest.mark.parametrize("other", [b'{"other tail":', b'{"firs', b'x{"first":'])
def test_a_cut_off_tail_is_kept_when_another_one_follows(tmp_path, seen_cut_off, other):
    source, path, store, collector = setup(tmp_path)
    whole = line(claude_message("one"))
    path.write_bytes(whole + b'{"first":')
    collector.scan_once([source])
    if seen_cut_off:
        path.write_bytes(whole)
        collector.scan_once([source])
    path.write_bytes(whole + other)
    result = collector.scan_once([source])
    assert (result.records, result.pending, result.errors) == (1, 1, 0)
    assert _fragments(store) == [
        (1, len(whole), b'{"first":', "abandoned"),
        (2, len(whole), other, "pending"),
    ]
    assert _generations(store) == [
        (1, len(whole), "first observation"),
        (2, len(whole), "incomplete tail replaced"),
    ]
    assert collector.scan_once([source]) == ScanResult()
    assert _verify(store)["checkpoint_gaps"] == []
    # The new tail is completed in its own generation.
    path.write_bytes(whole + other + b"\n")
    assert collector.scan_once([source]).records == 1
    assert _fragments(store) == [(1, len(whole), b'{"first":', "abandoned")]
    assert _verify(store) == {"integrity": "ok", "checkpoint_gaps": [], "raw_records": 3}
    store.close()
    # The record captured twice is still one prompt.
    summary = derive(tmp_path / "db.sqlite3", tmp_path / "corpus.sqlite3")
    assert summary["prompts"] == [("human", 1)]


@pytest.mark.parametrize("budget", [None, 1])
# The second one begins like the lost tail, but stands at another place.
@pytest.mark.parametrize("other", [b'{"other":', b'{"first":2'])
def test_a_cut_off_tail_is_kept_when_a_record_and_another_tail_follow(tmp_path, budget, other):
    source, path, store, collector = setup(tmp_path)
    whole, later = line({"n": 1}), line({"n": 2})
    path.write_bytes(whole + b'{"first":')
    collector.scan_file(source, path)
    path.write_bytes(whole + later + other)
    # With a small budget the scan ends after a record, and the next one goes on from there.
    for _ in range(6):
        collector.scan_file(source, path, budget=budget)
    end = len(whole + later)
    assert _fragments(store) == [
        (1, len(whole), b'{"first":', "abandoned"),
        (2, end, other, "pending"),
    ]
    assert [row[:2] for row in _generations(store)] == [(1, end), (2, end)]
    assert store.db.execute(
        "SELECT generation_id,start_offset,data FROM raw_records ORDER BY id"
    ).fetchall() == [
        (number, start, data)
        for number in (1, 2)
        for start, data in ((0, whole), (len(whole), later))
    ]
    assert _verify(store)["checkpoint_gaps"] == []
    store.close()


def test_a_tail_that_grows_or_is_completed_stays_in_its_generation(tmp_path):
    source, path, store, collector = setup(tmp_path)
    whole, later = line({"n": 1}), line({"n": 2})
    path.write_bytes(whole + later[:3])
    collector.scan_file(source, path)
    path.write_bytes(whole + later[:5])
    collector.scan_file(source, path)
    assert _fragments(store) == [(1, len(whole), later[:5], "pending")]
    # One scan finds the rest of the line and the start of the next one.
    path.write_bytes(whole + later + b'{"next":')
    assert collector.scan_file(source, path) == ScanResult(
        files=1, records=1, bytes=len(later), pending=1
    )
    assert _fragments(store) == [(1, len(whole + later), b'{"next":', "pending")]
    # A tail that was gone for a while and came back is the same one.
    with store.db:
        store.db.execute("UPDATE pending_fragments SET status='abandoned'")
    collector.scan_file(source, path)
    assert _fragments(store) == [(1, len(whole + later), b'{"next":', "pending")]
    assert _generations(store) == [(1, len(whole + later), "first observation")]
    store.close()


def test_a_tail_that_grows_too_long_stays_pending(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    monkeypatch.setattr("recurrence_ranger.capture.MAX_RECORD_BYTES", 32)
    whole = line({"n": 1})
    path.write_bytes(whole + b'{"half"')
    collector.scan_file(source, path)
    path.write_bytes(whole + b'{"half"' + b"x" * 40)
    assert collector.scan_file(source, path) == ScanResult(files=1, errors=1)
    assert _fragments(store) == [(1, len(whole), b'{"half"', "pending")]
    store.close()


def test_an_error_stays_open_only_while_the_problem_exists(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    dangling = path.parent / "link.jsonl"
    dangling.symlink_to(tmp_path / "target.jsonl")
    path.chmod(0)
    assert collector.scan_once([source]).errors == 2
    assert [(stage, resolved) for stage, _, resolved in _errors(store)] == [
        ("stat", False),
        ("capture", False),
    ]
    # An unavailable home says nothing about the files in it.
    projects = source.home / "projects"
    projects.rename(tmp_path / "unmounted")
    collector.scan_once([source])
    assert [resolved for _, _, resolved in _errors(store)] == [False, False]
    (tmp_path / "unmounted").rename(projects)
    (tmp_path / "target.jsonl").touch()
    collector.scan_once([source])
    assert [resolved for _, _, resolved in _errors(store)] == [True, False]
    path.unlink()
    collector.scan_once([source])
    assert [resolved for _, _, resolved in _errors(store)] == [True, True]
    store.close()


def test_a_file_deleted_after_the_listing_is_no_failure(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    monkeypatch.setattr(
        "recurrence_ranger.capture.conversation_files", lambda source, unreadable: [path]
    )
    assert collector.scan_once([source]) == ScanResult()
    assert _errors(store) == []
    store.close()


def test_the_number_of_waiting_files_includes_those_beyond_the_bound(tmp_path):
    source, path, store, collector = setup(tmp_path)
    for number in range(5):
        (path.parent / f"{number}.jsonl").write_bytes(line(claude_message("x", str(number))))
    first = collector.scan_once([source], max_files=2)
    assert (first.files, first.needed) == (2, 5)
    assert collector.scan_once([source], max_files=9).needed == 3
    assert collector.scan_once([source]).needed == 0
    store.close()


def test_a_configured_label_survives_a_run_without_the_manifest(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))

    def stored():
        return store.db.execute("SELECT label,origin FROM sources").fetchone()

    collector.scan_once([Source("claude", "claude-two", source.home, "home scan")])
    assert stored() == ("claude-two", "home scan")
    collector.scan_once([Source("claude", "Work", source.home, "manifest")])
    assert stored() == ("Work", "manifest")
    collector.scan_once([Source("claude", "claude-two", source.home, "home scan")])
    assert stored() == ("Work", "manifest")
    collector.scan_once([Source("claude", "Renamed", source.home, "manifest")])
    assert stored() == ("Renamed", "manifest")
    store.close()


def test_names_that_are_not_valid_text_do_not_stop_capture(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    folder = os.fsencode(path.parent)
    closed = folder + b"/closed\xff"
    os.mkdir(closed)
    os.symlink("/nonexistent/target", folder + b"/link\xff.jsonl")
    with open(folder + b"/name\xff.jsonl", "wb") as handle:
        handle.write(b"{}\n")
    os.chmod(closed, 0)
    try:
        result = collector.scan_once([source])
        assert (result.records, result.errors) == (2, 2)
        collector.scan_once([source])
    finally:
        os.chmod(closed, 0o700)
    failures = "SELECT path,stage FROM errors WHERE resolved_at IS NULL ORDER BY path"
    # Each stays one open error in later cycles.
    assert store.db.execute(failures).fetchall() == [
        (f"{path.parent}/closed\\xff", "walk"),
        (f"{path.parent}/link\\xff.jsonl", "stat"),
    ]
    assert store.db.execute("SELECT COUNT(*) FROM errors").fetchone() == (2,)
    store.close()


def _scanned(collector, monkeypatch):
    """Record which files each cycle opens, in order, without reading them."""
    opened = []

    def scan_file(source, path):
        opened.append(path.name.removesuffix(".jsonl"))
        return ScanResult(files=1, records=2, bytes=3, errors=4, pending=5)

    monkeypatch.setattr(collector, "scan_file", scan_file)
    return opened


def _files(folder, ages, now):
    for name, age in ages.items():
        path = folder / f"{name}.jsonl"
        path.write_bytes(b"{}\n")
        os.utime(path, (now - age, now - age))


def test_recent_files_come_first_and_leave_room_for_older_ones(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    now = 1_800_000_000
    monkeypatch.setattr("recurrence_ranger.capture.time.time", lambda: now)
    recent = {"r3": 30, "r1": 10, "r4": 3599, "r2": 20}
    # Older than an hour, or exactly that old: in the order of their names, not their ages.
    older = {"c": 9000, "a": 3600, "d": 4000, "b": 5000}
    _files(path.parent, recent | older, now)
    opened = _scanned(collector, monkeypatch)
    result = collector.scan_once([source], max_files=4)
    assert opened == ["r1", "r2", "a", "b"]
    assert result == ScanResult(files=4, records=8, bytes=12, errors=16, pending=20, needed=8)
    # The older files take turns, so one that cannot be read does not hold up the others.
    opened.clear()
    collector.scan_once([source], max_files=4)
    collector.scan_once([source], max_files=4)
    assert opened == ["r1", "r2", "c", "d", "r1", "r2", "a", "b"]
    # Room that recent files leave is used for older ones, and the other way round.
    opened.clear()
    collector.scan_once([source], max_files=7)
    assert opened == ["r1", "r2", "r3", "c", "d", "a", "b"]
    opened.clear()
    collector.scan_once([source], max_files=1)
    assert opened == ["r1"]
    store.close()


def test_recent_files_that_failed_take_turns_behind_the_others(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    now = 1_800_000_000
    monkeypatch.setattr("recurrence_ranger.capture.time.time", lambda: now)
    _files(path.parent, {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}, now)
    broken = {"a", "b", "c", "d"}
    opened = []

    def scan_file(source, path):
        opened.append(path.stem)
        return ScanResult(files=1, errors=1) if path.stem in broken else ScanResult(files=1)

    monkeypatch.setattr(collector, "scan_file", scan_file)

    def cycles(number):
        opened.clear()
        for _ in range(number):
            collector.scan_once([source], max_files=2)
        return "".join(opened)

    # Every file had its turn before one is tried a second time.
    assert cycles(3) == "abcdea"
    # The readable file stays in front; the failed ones follow in turn.
    assert cycles(3) == "ebeced"
    # A file that can be read again returns to its place by age.
    broken.remove("a")
    assert cycles(2) == "eaae"
    store.close()


def test_a_single_slot_goes_around_all_files_when_some_fail(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    now = 1_800_000_000
    monkeypatch.setattr("recurrence_ranger.capture.time.time", lambda: now)
    _files(path.parent, {"r": 1, "s": 2, "a": 4000, "b": 5000, "c": 6000}, now)
    broken = {"r", "s", "a", "b", "c"}
    opened = []

    def scan_file(source, path):
        opened.append(path.stem)
        return ScanResult(files=1, errors=1) if path.stem in broken else ScanResult(files=1)

    monkeypatch.setattr(collector, "scan_file", scan_file)

    def cycles(number):
        opened.clear()
        for _ in range(number):
            assert collector.scan_once([source], max_files=1).files == 1
        return "".join(opened)

    # The recent files come first, and every file had its turn before one is tried again.
    first = cycles(5)
    assert first[:2] == "rs"
    assert sorted(first[2:]) == ["a", "b", "c"]
    # The turns stay in that order.
    assert cycles(7) == first + "rs"
    # An older file that can be read again is not held up by the failing recent ones.
    broken.remove("b")
    cycles(5)
    assert cycles(3) == "bbb"
    # A new recent file goes before an older one that can be read.
    _files(path.parent, {"t": 3}, now)
    assert cycles(2) == "tt"
    store.close()


def test_recent_files_may_use_the_whole_bound_when_nothing_is_older(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    now = 1_800_000_000
    monkeypatch.setattr("recurrence_ranger.capture.time.time", lambda: now)
    _files(path.parent, {"a": 3, "b": 2, "c": 1, "d": 4}, now)
    opened = _scanned(collector, monkeypatch)
    collector.scan_once([source], max_files=3)
    assert opened == ["c", "b", "a"]
    store.close()


def test_a_change_of_size_or_time_alone_is_enough_to_scan_again(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line(claude_message("first")))
    collector.scan_once([source])
    assert collector.scan_once([source]).files == 0
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    assert collector.scan_once([source]).files == 1
    with path.open("ab") as handle:
        handle.write(line(claude_message("second", "two")))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
    assert collector.scan_once([source]).records == 1
    store.close()


def test_a_scan_ends_at_its_byte_budget_and_continues_there(tmp_path):
    source, path, store, _ = setup(tmp_path)
    one = line({"n": 1})
    path.write_bytes(one * 5)
    collector = Collector(store, file_budget=2 * len(one))
    expected = ScanResult(files=1, records=2, bytes=2 * len(one), needed=1)
    assert collector.scan_once([source]) == expected
    assert collector.scan_once([source]) == expected
    assert collector.scan_once([source]).records == 1
    assert collector.scan_once([source]).needed == 0
    assert store.db.execute(
        "SELECT start_offset,end_offset FROM raw_records ORDER BY id"
    ).fetchall() == [(n * len(one), (n + 1) * len(one)) for n in range(5)]
    store.close()


def test_a_record_of_exactly_the_limit_is_kept(tmp_path, monkeypatch):
    source, path, store, collector = setup(tmp_path)
    record = line({"n": 1})
    path.write_bytes(record)
    monkeypatch.setattr("recurrence_ranger.capture.MAX_RECORD_BYTES", len(record))
    assert collector.scan_file(source, path) == ScanResult(files=1, records=1, bytes=len(record))
    store.close()


def test_every_generation_is_numbered_and_says_why_it_began(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line({"n": 1}) + line({"n": 2}) + b'{"tail"')
    collector.scan_file(source, path)
    path.write_bytes(line({"n": 1}))
    collector.scan_file(source, path)
    path.write_bytes(line({"n": 9}))
    collector.scan_file(source, path)
    other = path.with_suffix(".new")
    other.write_bytes(line({"n": 9}))
    other.replace(path)
    collector.scan_file(source, path)
    assert store.db.execute("SELECT number,reason FROM generations ORDER BY id").fetchall() == [
        (1, "first observation"),
        (2, "truncation"),
        (3, "committed prefix changed"),
        (4, "replacement"),
    ]
    assert store.db.execute("SELECT generation_id,status FROM pending_fragments").fetchall() == [
        (1, "abandoned")
    ]
    store.close()


@pytest.mark.parametrize(
    ("number", "stored"),
    [(7, 7), (2**63 - 1, 2**63 - 1), (2**63, -(2**63)), (2**64 - 1, -1)],
)
@pytest.mark.parametrize("field", ["st_dev", "st_ino"])
def test_a_device_or_inode_of_any_size_is_stored(tmp_path, monkeypatch, field, number, stored):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line({"n": 1}))
    fstat = os.fstat
    numbers = {"st_dev": 3, "st_ino": 5, field: number}

    def numbered(descriptor):
        real = fstat(descriptor)
        return SimpleNamespace(st_size=real.st_size, st_mtime_ns=real.st_mtime_ns, **numbers)

    monkeypatch.setattr("recurrence_ranger.capture.os.fstat", numbered)
    first = collector.scan_file(source, path)
    # The same file is recognized; it does not look replaced.
    second = collector.scan_file(source, path)
    monkeypatch.undo()
    assert (first.records, first.errors) == (1, 0)
    assert second == ScanResult(files=1)
    expected = {"st_dev": 3, "st_ino": 5, field: stored}
    assert store.db.execute("SELECT number,device,inode,reason FROM generations").fetchall() == [
        (1, expected["st_dev"], expected["st_ino"], "first observation")
    ]
    store.close()


def test_every_name_of_a_home_and_a_file_is_kept(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line({"n": 1}))
    link = tmp_path / "link"
    link.symlink_to(source.home)
    linked = Source("claude", "Claude", link, "home scan", ("/other/name",))
    collector.scan_once([linked])
    [(home, available)] = store.db.execute("SELECT home,available FROM sources").fetchall()
    assert (home, available) == (str(link), 1)
    assert sorted(store.db.execute("SELECT path,origin FROM source_aliases")) == [
        ("/other/name", "discovered alias"),
        (str(link), "home scan"),
    ]
    assert store.db.execute(
        "SELECT f.path,a.path FROM files f JOIN file_aliases a ON a.file_id=f.id"
    ).fetchall() == [(str(path), str(link / "projects" / "project" / "session.jsonl"))]
    store.close()


def test_one_unavailable_source_does_not_hide_the_next(tmp_path):
    source, path, store, collector = setup(tmp_path)
    path.write_bytes(line({"n": 1}))
    absent = Source("codex", "Codex", tmp_path / "absent", "test")
    assert collector.scan_once([absent, source]).records == 1
    store.close()


def test_a_later_message_can_name_the_project_of_its_session(tmp_path):
    source, path, store, collector = setup(tmp_path)
    first, second, third = (claude_message(name, name) for name in "abc")
    del first["cwd"]
    third["cwd"] = "/elsewhere"
    path.write_bytes(line(first) + line(second) + line(third))
    collector.scan_file(source, path)
    assert store.db.execute("SELECT project FROM sessions").fetchall() == [("/project",)]
    assert store.db.execute("SELECT project FROM messages ORDER BY record_id").fetchall() == [
        (None,),
        ("/project",),
        ("/elsewhere",),
    ]
    store.close()
