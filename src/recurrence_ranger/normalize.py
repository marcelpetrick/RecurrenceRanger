"""Best-effort message views derived from retained raw JSONL records."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path

PARSER_VERSION = 1
_ROLLOUT_ID = re.compile(r"([0-9a-f]{8}-[0-9a-f-]{27,})\.jsonl$")


@dataclass(frozen=True)
class Block:
    kind: str
    text: str | None
    data_json: str | None


@dataclass(frozen=True)
class Message:
    session: str
    source_message_id: str | None
    role: str
    kind: str
    timestamp: str | None
    project: str | None
    text: str | None
    parent_id: str | None
    blocks: tuple[Block, ...]


def _blocks(content: object) -> tuple[Block, ...]:
    if isinstance(content, str):
        return (Block("text", content, None),)
    if not isinstance(content, list):
        return ()
    blocks = []
    for item in content:
        if isinstance(item, str):
            blocks.append(Block("text", item, None))
        elif isinstance(item, dict):
            kind = str(item.get("type", "structured"))
            text = item.get("text")
            if not isinstance(text, str):
                text = None
            encoded = json.dumps(item, ensure_ascii=False)
            blocks.append(Block(kind, text, encoded if len(encoded) <= 16_384 else None))
    return tuple(blocks)


def _storable(value: str) -> str:
    """Escape lone surrogates, which JSON can carry but SQLite cannot store as text.

    A log line cut in the middle of an emoji decodes to one. The raw record keeps the bytes.
    """
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _optional(value: str | None) -> str | None:
    return None if value is None else _storable(value)


def _storable_message(message: Message) -> Message:
    return replace(
        message,
        session=_storable(message.session),
        source_message_id=_optional(message.source_message_id),
        role=_storable(message.role),
        timestamp=_optional(message.timestamp),
        project=_optional(message.project),
        text=_optional(message.text),
        parent_id=_optional(message.parent_id),
        blocks=tuple(
            Block(_storable(block.kind), _optional(block.text), _optional(block.data_json))
            for block in message.blocks
        ),
    )


def _codex_session(path: Path) -> str:
    found = _ROLLOUT_ID.search(path.name)
    return found.group(1) if found else str(path)


def codex_session_project(path: Path, data: bytes) -> tuple[str, str] | None:
    """Read project metadata from the rollout header when available."""
    try:
        record = json.loads(data)
    except ValueError, RecursionError:
        return None
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("cwd"), str):
        return None
    return _codex_session(path), _storable(payload["cwd"])


def parse_record(tool: str, path: Path, data: bytes) -> tuple[str, str | None, Message | None]:
    """Return parse status, error, and optional message without discarding source bytes.

    Decoding and re-encoding recurse once per nesting level, so a deeply nested line raises
    RecursionError. That is a property of the record, not of the collector: it is reported
    as malformed like any other undecodable line instead of aborting the whole scan.
    """
    try:
        status, error, message = _parse(tool, path, data)
    except RecursionError:
        return "malformed", "record nests too deeply to decode", None
    return status, error, _storable_message(message) if message else None


def _parse(tool: str, path: Path, data: bytes) -> tuple[str, str | None, Message | None]:
    try:
        record = json.loads(data)
    except ValueError as error:
        # Besides invalid JSON and encoding this covers an integer too long to convert.
        return "malformed", str(error)[:500], None
    if not isinstance(record, dict):
        return "unsupported", "JSON root is not an object", None
    if path.name == "history.jsonl":
        value = record.get("display") if tool == "claude" else record.get("text")
        if not isinstance(value, str):
            return "unsupported", "history entry has no text", None
        session = record.get("sessionId") or record.get("session_id") or "unknown"
        stamp = record.get("timestamp") or record.get("ts")
        project = record.get("project")
        return (
            "parsed",
            None,
            Message(
                str(session),
                None,
                "user",
                "history",
                str(stamp) if stamp else None,
                str(project) if project else None,
                value,
                None,
                (Block("text", value, None),),
            ),
        )
    kind = record.get("type")
    if not isinstance(kind, str):
        return "unsupported", "missing record type", None
    if tool == "claude":
        if kind not in {"user", "assistant"}:
            return "parsed", None, None
        inner = record.get("message")
        if not isinstance(inner, dict):
            return "unsupported", "message field is not an object", None
        blocks = _blocks(inner.get("content"))
        session = record.get("sessionId") or path.stem
        return (
            "parsed",
            None,
            Message(
                str(session),
                str(record["uuid"]) if record.get("uuid") else None,
                str(inner.get("role") or kind),
                kind,
                str(record["timestamp"]) if record.get("timestamp") else None,
                str(record["cwd"]) if record.get("cwd") else None,
                "\n".join(block.text for block in blocks if block.text is not None) or None,
                str(record["parentUuid"]) if record.get("parentUuid") else None,
                blocks,
            ),
        )
    if tool == "codex":
        if kind == "event_msg":
            payload = record.get("payload")
            if isinstance(payload, dict) and payload.get("type") in {
                "user_message",
                "agent_message",
            }:
                value = payload.get("message")
                if isinstance(value, str):
                    role = "user" if payload["type"] == "user_message" else "assistant"
                    return (
                        "parsed",
                        None,
                        Message(
                            _codex_session(path),
                            None,
                            role,
                            str(payload["type"]),
                            str(record["timestamp"]) if record.get("timestamp") else None,
                            None,
                            value,
                            None,
                            (Block("text", value, None),),
                        ),
                    )
            return "parsed", None, None
        if kind != "response_item":
            return "parsed", None, None
        payload = record.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "message":
            return "parsed", None, None
        blocks = _blocks(payload.get("content"))
        return (
            "parsed",
            None,
            Message(
                _codex_session(path),
                str(payload["id"]) if payload.get("id") else None,
                str(payload.get("role") or "unknown"),
                "message",
                str(record["timestamp"]) if record.get("timestamp") else None,
                None,
                "\n".join(block.text for block in blocks if block.text is not None) or None,
                None,
                blocks,
            ),
        )
    return "unsupported", f"unknown tool: {tool}", None
