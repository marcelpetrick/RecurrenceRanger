import json
from pathlib import Path

import pytest

from recurrence_ranger.normalize import Block, Message, codex_session_project, parse_record

CLAUDE = Path("/home/user/.claude/projects/repo/session.jsonl")
ROLLOUT = Path("rollout-2026-09-21T00-00-00-12345678-1234-1234-1234-123456789012.jsonl")
HISTORY = Path("/home/user/.claude/history.jsonl")


def _line(value):
    return json.dumps(value).encode()


def test_malformed_and_unsupported_records_keep_their_bytes():
    status, error, message = parse_record("claude", CLAUDE, b"{not json")
    assert (status, message) == ("malformed", None)
    assert error
    assert parse_record("claude", CLAUDE, b"[1,2]") == (
        "unsupported",
        "JSON root is not an object",
        None,
    )
    assert parse_record("claude", CLAUDE, _line({"sessionId": "s"})) == (
        "unsupported",
        "missing record type",
        None,
    )
    assert parse_record("claude", CLAUDE, _line({"type": "user", "message": "text"})) == (
        "unsupported",
        "message field is not an object",
        None,
    )
    assert parse_record("nushell", CLAUDE, _line({"type": "user"})) == (
        "unsupported",
        "unknown tool: nushell",
        None,
    )


def test_claude_metadata_records_parse_without_a_message():
    assert parse_record("claude", CLAUDE, _line({"type": "queue-operation"})) == (
        "parsed",
        None,
        None,
    )


def test_claude_user_record_keeps_identifiers_and_mixed_blocks():
    status, error, message = parse_record(
        "claude",
        CLAUDE,
        _line(
            {
                "type": "user",
                "sessionId": "session-1",
                "uuid": "uuid-1",
                "parentUuid": "uuid-0",
                "timestamp": "2026-09-21T10:00:00Z",
                "cwd": "/repo",
                "message": {
                    "role": "user",
                    "content": [
                        "plain string block",
                        {"type": "text", "text": "add tests"},
                        {"type": "image", "source": {"data": "..."}},
                        42,
                    ],
                },
            }
        ),
    )
    assert (status, error) == ("parsed", None)
    assert message.session == "session-1"
    assert message.source_message_id == "uuid-1"
    assert message.parent_id == "uuid-0"
    assert message.project == "/repo"
    assert message.timestamp == "2026-09-21T10:00:00Z"
    assert message.text == "plain string block\nadd tests"
    assert [block.kind for block in message.blocks] == ["text", "text", "image"]
    assert message.blocks[2].text is None
    assert json.loads(message.blocks[2].data_json)["type"] == "image"


def test_an_oversized_block_keeps_its_text_without_the_encoded_copy():
    _, _, message = parse_record(
        "claude",
        CLAUDE,
        _line(
            {
                "type": "assistant",
                "sessionId": "s",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "x" * 20000}],
                },
            }
        ),
    )
    assert message.blocks[0].data_json is None
    assert len(message.blocks[0].text) == 20000
    assert message.source_message_id is None
    assert message.timestamp is None


def test_a_claude_record_without_content_has_no_text():
    _, _, message = parse_record(
        "claude",
        CLAUDE,
        _line({"type": "user", "message": {"role": "user", "content": {"unexpected": True}}}),
    )
    assert message.session == "session"
    assert message.text is None
    assert message.blocks == ()


def test_history_entries_use_each_tool_field():
    _, _, claude = parse_record(
        "claude", HISTORY, _line({"display": "add tests", "sessionId": "s", "timestamp": 1})
    )
    assert (claude.kind, claude.role, claude.text) == ("history", "user", "add tests")
    assert claude.timestamp == "1"
    _, _, codex = parse_record(
        "codex", HISTORY, _line({"text": "add CI", "session_id": "c", "ts": 2, "project": "/repo"})
    )
    assert (codex.session, codex.text, codex.project) == ("c", "add CI", "/repo")
    assert parse_record("claude", HISTORY, _line({"sessionId": "s"})) == (
        "unsupported",
        "history entry has no text",
        None,
    )


def test_a_history_entry_without_a_session_is_marked_unknown():
    _, _, message = parse_record("claude", HISTORY, _line({"display": "add tests"}))
    assert (message.session, message.timestamp, message.project) == ("unknown", None, None)


def test_codex_events_and_response_items():
    _, _, user_event = parse_record(
        "codex",
        ROLLOUT,
        _line({"type": "event_msg", "payload": {"type": "user_message", "message": "add tests"}}),
    )
    assert (user_event.role, user_event.kind) == ("user", "user_message")
    assert user_event.session == "12345678-1234-1234-1234-123456789012"
    _, _, agent_event = parse_record(
        "codex",
        ROLLOUT,
        _line({"type": "event_msg", "payload": {"type": "agent_message", "message": "done"}}),
    )
    assert agent_event.role == "assistant"
    assert parse_record(
        "codex", ROLLOUT, _line({"type": "event_msg", "payload": {"type": "token_count"}})
    ) == ("parsed", None, None)
    assert parse_record(
        "codex",
        ROLLOUT,
        _line({"type": "event_msg", "payload": {"type": "user_message", "message": [1]}}),
    ) == ("parsed", None, None)
    assert parse_record("codex", ROLLOUT, _line({"type": "turn_context"})) == ("parsed", None, None)
    assert parse_record(
        "codex", ROLLOUT, _line({"type": "response_item", "payload": {"type": "reasoning"}})
    ) == ("parsed", None, None)
    _, _, item = parse_record(
        "codex",
        ROLLOUT,
        _line(
            {
                "type": "response_item",
                "timestamp": "2026-09-21T11:00:00Z",
                "payload": {
                    "type": "message",
                    "id": "msg-1",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "add CI"}],
                },
            }
        ),
    )
    assert (item.source_message_id, item.role, item.text) == ("msg-1", "user", "add CI")
    _, _, unnamed = parse_record(
        "codex",
        ROLLOUT,
        _line({"type": "response_item", "payload": {"type": "message", "content": "hi"}}),
    )
    assert (unnamed.role, unnamed.source_message_id) == ("unknown", None)


def test_an_unnamed_rollout_file_falls_back_to_its_path():
    path = Path("/tmp/sessions/other.jsonl")
    _, _, message = parse_record(
        "codex",
        path,
        _line({"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}}),
    )
    assert message.session == str(path)


def test_session_project_is_read_only_from_a_rollout_header():
    assert codex_session_project(ROLLOUT, b"{broken") is None
    assert codex_session_project(ROLLOUT, b"[]") is None
    assert codex_session_project(ROLLOUT, _line({"type": "event_msg"})) is None
    assert codex_session_project(ROLLOUT, _line({"type": "session_meta", "payload": None})) is None
    assert (
        codex_session_project(ROLLOUT, _line({"type": "session_meta", "payload": {"id": "x"}}))
        is None
    )
    assert codex_session_project(
        ROLLOUT, _line({"type": "session_meta", "payload": {"id": "x", "cwd": "/repo"}})
    ) == ("12345678-1234-1234-1234-123456789012", "/repo")


# Far deeper than any interpreter stack allows, so decoding always overflows.
TOO_DEEP = b'{"type":"user","message":' + b"[" * 1_000_000 + b"]" * 1_000_000 + b"}"


def test_a_record_nested_too_deeply_is_malformed_not_fatal():
    assert parse_record("claude", CLAUDE, TOO_DEEP) == (
        "malformed",
        "record nests too deeply to decode",
        None,
    )
    assert codex_session_project(ROLLOUT, TOO_DEEP) is None


STAMP = "2026-09-21T00:00:00Z"
SESSION = "12345678-1234-1234-1234-123456789012"


@pytest.mark.parametrize(
    ("tool", "path", "record", "expected"),
    [
        (
            "claude",
            Path("history.jsonl"),
            {"sessionId": "s", "timestamp": 17, "project": "/p", "display": "typed"},
            Message(
                "s",
                None,
                "user",
                "history",
                "17",
                "/p",
                "typed",
                None,
                (Block("text", "typed", None),),
            ),
        ),
        (
            "codex",
            Path("history.jsonl"),
            {"session_id": "s", "ts": 17, "text": "typed"},
            Message(
                "s",
                None,
                "user",
                "history",
                "17",
                None,
                "typed",
                None,
                (Block("text", "typed", None),),
            ),
        ),
        (
            "claude",
            Path("stem.jsonl"),
            {
                "type": "assistant",
                "uuid": "u",
                "parentUuid": "p",
                "timestamp": STAMP,
                "cwd": "/w",
                "message": {
                    "role": "model",
                    "content": ["one", {"text": "zwei: ü"}, {"type": "tool_use", "id": 1}],
                },
            },
            Message(
                "stem",
                "u",
                "model",
                "assistant",
                STAMP,
                "/w",
                "one\nzwei: ü",
                "p",
                (
                    Block("text", "one", None),
                    Block("structured", "zwei: ü", '{"text": "zwei: ü"}'),
                    Block("tool_use", None, '{"type": "tool_use", "id": 1}'),
                ),
            ),
        ),
        (
            "codex",
            ROLLOUT,
            {
                "type": "event_msg",
                "timestamp": STAMP,
                "payload": {"type": "agent_message", "message": "done"},
            },
            Message(
                SESSION,
                None,
                "assistant",
                "agent_message",
                STAMP,
                None,
                "done",
                None,
                (Block("text", "done", None),),
            ),
        ),
        (
            "codex",
            ROLLOUT,
            {
                "type": "response_item",
                "timestamp": STAMP,
                "payload": {"type": "message", "id": "m", "content": ["a", "b"]},
            },
            Message(
                SESSION,
                "m",
                "unknown",
                "message",
                STAMP,
                None,
                "a\nb",
                None,
                (Block("text", "a", None), Block("text", "b", None)),
            ),
        ),
    ],
)
def test_every_field_of_a_message_is_read(tool, path, record, expected):
    assert parse_record(tool, path, json.dumps(record).encode()) == ("parsed", None, expected)


def test_a_message_without_a_role_takes_the_record_type():
    record = {"type": "user", "message": {"content": "hi"}}
    _, _, message = parse_record("claude", Path("s.jsonl"), json.dumps(record).encode())
    assert message.role == "user"


def test_an_event_without_a_payload_holds_no_message():
    record = {"type": "event_msg", "payload": ["user_message"]}
    assert parse_record("codex", ROLLOUT, json.dumps(record).encode()) == ("parsed", None, None)


def test_a_large_block_keeps_its_text_but_no_second_copy():
    def block(size):
        item = {"type": "x", "text": "t" * size}
        record = {"type": "user", "message": {"content": [item]}}
        _, _, message = parse_record("claude", Path("s.jsonl"), json.dumps(record).encode())
        return len(json.dumps(item)), message.blocks[0]

    overhead = block(0)[0]
    length, largest = block(16_384 - overhead)
    assert length == len(largest.data_json) == 16_384
    _, larger = block(16_385 - overhead)
    assert (larger.data_json, len(larger.text)) == (None, 16_385 - overhead)


def test_every_text_of_a_message_can_be_stored():
    broken, stored = "x\ud83d", "x\\ud83d"
    record = {
        "type": "user",
        "sessionId": broken,
        "uuid": broken,
        "parentUuid": broken,
        "timestamp": broken,
        "cwd": broken,
        "message": {"role": broken, "content": broken},
    }
    _, _, message = parse_record("claude", Path("s.jsonl"), json.dumps(record).encode())
    assert message == Message(
        stored,
        stored,
        stored,
        "user",
        stored,
        stored,
        stored,
        stored,
        (Block("text", stored, None),),
    )


def test_a_malformed_record_says_why():
    status, error, message = parse_record("claude", Path("s.jsonl"), b"{oops")
    assert (status, message) == ("malformed", None)
    assert error.startswith("Expecting property name")
