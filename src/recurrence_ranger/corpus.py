"""Derive an auditable prompt corpus from a fixed raw-record watermark."""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from heapq import heapify, heappop, heappush
from itertools import groupby
from pathlib import Path
from typing import NamedTuple, cast

from recurrence_ranger import classify, derived, extract, stages
from recurrence_ranger.normalize import PARSER_VERSION
from recurrence_ranger.store import connect_read_only, utc_now

GENERATED_PREFIXES = (
    "# AGENTS.md instructions",
    "This session is being continued from a previous conversation",
    "Base directory for this skill:",
    "- You are a conversation title generator",
    "-\nYou are a conversation title generator",
    "You are a conversation title generator",
    "<environment_context>",
    "<subagent_notification>",
    "<recommended_plugins>",
    "<turn_aborted>",
    "<task-notification>",
    "<local-command-",
    "<skill>",
    "<user_action>",
    "<user_shell_command>",
    "<bash-",
    "<codex_internal_context",
    "<command-name>",
    "[Request interrupted",
    "[SYSTEM NOTIFICATION - NOT USER INPUT]",
    "[Your previous response had no visible output.",
)

PASTED_TEXT = re.compile(r"\[Pasted text #\d+(?: \+(\d{1,9}) lines?)?\]")
LINE_BREAK = re.compile(r"\r\n|\r|\n")
# The transcript puts pasted text between these tags, on lines of their own.
PASTE_TAGS = re.compile(r"\n{0,2}<pasted_content\b[^>]*>\n|\n</pasted_content\b[^>]*>\n?")

# The most complete record of a turn becomes its primary record.
KIND_PRIORITY = {"user": 0, "message": 0, "user_message": 1, "history": 2}

SCHEMA = """
CREATE TABLE IF NOT EXISTS corpus_runs (
  id INTEGER PRIMARY KEY, source_path TEXT NOT NULL, watermark INTEGER NOT NULL,
  parser_version INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompts (
  id INTEGER PRIMARY KEY, profile TEXT NOT NULL, session TEXT NOT NULL,
  timestamp TEXT, project TEXT, text TEXT NOT NULL, primary_record_id INTEGER NOT NULL UNIQUE,
  authorship TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS occurrences (
  record_id INTEGER PRIMARY KEY, profile TEXT NOT NULL, session TEXT NOT NULL,
  origin TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL,
  prompt_id INTEGER REFERENCES prompts(id)
);
CREATE INDEX IF NOT EXISTS idx_occurrences_prompt ON occurrences(prompt_id);
CREATE INDEX IF NOT EXISTS idx_prompts_profile ON prompts(profile);
"""


@dataclass(frozen=True)
class Candidate:
    record_id: int
    profile: str
    tool: str
    session: str
    kind: str
    timestamp: str | None
    project: str | None
    text: str | None
    session_origin: str | None = None
    generation: int = 0
    digest: str = ""
    source_message_id: str | None = None


@dataclass(frozen=True)
class Turn:
    """One record together with its copies; the first member stands for all of them."""

    text: str
    when: float | None
    members: list[Candidate]


# What a turn is matched to: time, text and id of a prompt, or a place for no prompt at all.
type Place = tuple[float, str, int]


class Prompt(NamedTuple):
    """What is needed to find the prompt that another record repeats."""

    id: int
    kind: str
    when: float
    text: str


class Decision(NamedTuple):
    """A label or a review of an earlier derivation."""

    by_hand: bool
    row: tuple
    themes: tuple[str, ...] = ()


# The profile, session and text of a prompt.
type Key = tuple[str, str, str]

# The id and the time of every prompt with the same key, in the order of the ids.
type Repeats = dict[Key, list[tuple[int, str | None]]]


class Decisions:
    """All labels, or all reviews, of an earlier derivation."""

    def __init__(self) -> None:
        # By the id of the earlier prompt.
        self.made: dict[int, Decision] = {}
        # The first one made by hand, and the first one of the model, for each key.
        self.first: dict[tuple[Key, bool], Decision] = {}

    def add(self, prompt_id: int, key: Key, decision: Decision) -> None:
        """Add a decision; they come in the order of the earlier prompts."""
        self.made[prompt_id] = decision
        self.first.setdefault((key, decision.by_hand), decision)

    def choose(
        self, key: Key, own: int | None, human: bool, *, copies: bool = True
    ) -> Decision | None:
        """Pick the decision for a prompt among those made for its text in its session.

        The same text can recur in one session as separate prompts. A decision made by hand
        for this very prompt, whose earlier id is own, comes first. Then comes one made by hand
        for a repeat of it, then the earliest answer of the model. A prompt of uncertain
        authorship keeps only decisions made by hand, because the model is not asked about it.
        Without copies only the decision for this very prompt counts.
        """
        mine = self.made.get(own) if own else None
        by_hand = mine if mine and mine.by_hand else None
        model = mine
        if copies:
            by_hand = by_hand or self.first.get((key, True))
            model = self.first.get((key, False))
        return by_hand or (model if human else None)


def _seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if value.isdigit():
            number = int(value)
            return number / 1000 if number > 10**12 else float(number)
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError, OverflowError:
        return None


def _identities(candidates: list[Candidate]) -> dict[int, tuple]:
    """Identify each record, so that copies of one record in several files share an identity.

    Moving a transcript to an archive or rewriting it makes capture store its records again
    under a new file or generation. A copied home repeats them under another profile, and a
    forked session under another session id. The message id names a record where the source
    has one. Otherwise the exact line does, together with how often it already occurred in
    the same generation: a line repeated within one file is a repeated turn, not a copy.

    Only the time tells a copy in another session from the same words typed there, so a
    record without one is compared within its own session.
    """
    seen: dict[tuple, int] = {}
    identities: dict[int, tuple] = {}
    for candidate in sorted(candidates, key=lambda c: c.record_id):
        place = candidate.timestamp or (candidate.profile, candidate.session)
        owner = (candidate.tool, candidate.kind, place)
        if candidate.source_message_id:
            identities[candidate.record_id] = (
                *owner,
                candidate.source_message_id,
                candidate.text,
            )
            continue
        line = (candidate.generation, *owner, candidate.digest)
        seen[line] = seen.get(line, 0) + 1
        identities[candidate.record_id] = (*owner, candidate.digest, seen[line])
    return identities


def _decision(candidate: Candidate, raw: bytes | None) -> tuple[str, str]:
    text = candidate.text
    if candidate.session_origin == "subagent":
        return "excluded", "Codex subagent task"
    if candidate.session_origin == "exec":
        return "excluded", "automated Codex exec session"
    if candidate.tool == "claude" and candidate.kind == "user":
        # Only these records carry the flags that decide authorship, so the derivation
        # reads the stored bytes for them alone.
        try:
            record = json.loads(raw or b"")
        except ValueError, RecursionError:
            return "uncertain", "raw record cannot be parsed"
        if record.get("toolUseResult") is not None:
            return "excluded", "tool result"
        prompt_source = record.get("promptSource")
        if isinstance(prompt_source, str) and prompt_source in {"system", "sdk"}:
            return "excluded", "generated system or SDK prompt"
        if record.get("isCompactSummary") or record.get("isVisibleInTranscriptOnly"):
            return "excluded", "generated compaction summary"
        if record.get("isMeta"):
            return "excluded", "generated metadata"
        if record.get("isSidechain"):
            return "excluded", "subagent sidechain"
        if prompt_source is not None and not isinstance(prompt_source, str):
            return "uncertain", "unknown form of prompt source"
        content = (record.get("message") or {}).get("content")
        if isinstance(content, list) and any(
            not isinstance(block, dict) or block.get("type") != "text" for block in content
        ):
            return "uncertain", "mixed or nontext content"
    if not text or not text.strip():
        return "uncertain", "no text; inspect raw content or attachment"
    stripped = text.lstrip()
    if stripped.startswith(GENERATED_PREFIXES):
        return "excluded", "generated context or notification"
    if stripped.startswith(("<command-message>", "<image", "[Image:")):
        return "uncertain", "command expansion or attachment"
    return "human", "prompt-oriented source record"


def _repeats(output: sqlite3.Connection) -> Repeats:
    repeats: Repeats = {}
    for prompt_id, timestamp, *key in output.execute(
        "SELECT id,timestamp,profile,session,text FROM prompts ORDER BY id"
    ):
        repeats.setdefault(cast(Key, tuple(key)), []).append((prompt_id, timestamp))
    return repeats


def _previous_decisions(output: sqlite3.Connection) -> tuple[Repeats, Decisions, Decisions]:
    """Read the prompts, labels and reviews of an earlier derivation.

    Prompt ids belong to one derivation, so decisions are carried by profile, session and
    exact prompt text instead. Nothing is carried for a prompt whose text changed. A failed
    answer is no decision: it is not carried, so the prompt is asked again. The same holds for
    a model answer to an earlier version of the question; decisions made without the model do
    not depend on it. Labels and reviews answer different questions, so each is carried
    whatever became of the other one. A review brings only its own themes.
    """
    tables = {row[0] for row in output.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    labels, reviews = Decisions(), Decisions()
    if "prompts" not in tables:
        return {}, labels, reviews
    if "relevance" in tables:
        # Corpora labelled before the note column existed hold no notes.
        columns = {row[1] for row in output.execute("PRAGMA table_info(relevance)")}
        note = "r.note" if "note" in columns else "NULL"
        for prompt_id, profile, session, text, by_hand, *row in output.execute(
            f"""SELECT p.id,p.profile,p.session,p.text,r.model='manual',
                      r.label,r.model,r.prompt_version,r.classified_at,r.truncated,{note}
               FROM prompts p JOIN relevance r ON r.prompt_id=p.id
               WHERE {derived.without_model_error(note)} AND NOT {classify.OUTDATED}
               ORDER BY p.id"""
        ):
            labels.add(prompt_id, (profile, session, text), Decision(bool(by_hand), tuple(row)))
    if "extraction_reviews" in tables:
        themes: dict[int, list[str]] = {}
        if "guideline_occurrences" in tables:
            for prompt_id, theme in output.execute(
                "SELECT prompt_id,theme FROM guideline_occurrences"
            ):
                themes.setdefault(prompt_id, []).append(theme)
        for prompt_id, profile, session, text, by_hand, *row in output.execute(
            f"""SELECT p.id,p.profile,p.session,p.text,x.model='manual',
                      x.model,x.extractor_version,x.reviewed_at,x.note
               FROM prompts p JOIN extraction_reviews x ON x.prompt_id=p.id
               WHERE {derived.without_model_error("x.note")} AND NOT {extract.OUTDATED}
               ORDER BY p.id"""
        ):
            own_themes = tuple(themes.get(prompt_id, ()))
            decision = Decision(bool(by_hand), tuple(row), own_themes)
            reviews.add(prompt_id, (profile, session, text), decision)
    return _repeats(output), labels, reviews


def _same_prompts(
    earlier: list[tuple[int, str | None]], new: list[tuple[int, str | None]]
) -> dict[int, int]:
    """Pair the prompts of two derivations that repeat one text, as new id to earlier id.

    The time of a prompt can change by up to a minute when another record of it is captured.
    Prompts with the same time are paired first, by their order. Of the others the two closest
    in time are paired until none are left within a minute. The prompts chosen this way are
    then paired in the order of their times, so that no prompt overtakes another one.
    """

    def places(prompts: list[tuple[int, str | None]]) -> dict[tuple, int]:
        """Return the ids by time, or by its text if unreadable, and number at that time."""
        seen: Counter[float | str | None] = Counter()
        found: dict[tuple, int] = {}
        for prompt_id, timestamp in prompts:
            when = _seconds(timestamp)
            time = timestamp if when is None else when
            seen[time] += 1
            found[time, seen[time]] = prompt_id
        return found

    old, now = places(earlier), places(new)
    pairs = {now.pop(place): old.pop(place) for place in old.keys() & now.keys()}
    # All that is left in the order of time, between two ends that are close to nothing. Only
    # neighbours can be the closest two, and pairing them makes those around them neighbours.
    line = sorted(
        (*place, is_new, prompt_id)
        for is_new, prompts in ((False, old), (True, now))
        for place, prompt_id in prompts.items()
        if isinstance(place[0], float)
    )
    line = [(-math.inf, 0, False, 0), *line, (math.inf, 0, False, 0)]
    before = [index - 1 for index in range(len(line))]
    after = [index + 1 for index in range(len(line))]
    gaps = [(line[right][0] - line[right - 1][0], right - 1, right) for right in after[:-1]]
    heapify(gaps)
    chosen: set[int] = set()
    while gaps[0][0] <= 60:
        _, left, right = heappop(gaps)
        if line[left][2] == line[right][2] or chosen & {left, right}:
            continue
        chosen |= {left, right}
        left, right = before[left], after[right]
        after[left], before[right] = right, left
        heappush(gaps, (line[right][0] - line[left][0], left, right))
    ids: tuple[list[int], list[int]] = [], []
    for index in sorted(chosen):
        ids[line[index][2]].append(line[index][3])
    return pairs | dict(zip(ids[True], ids[False], strict=True))


def _carry(
    output: sqlite3.Connection, earlier: Repeats, labels: Decisions, reviews: Decisions
) -> tuple[int, int]:
    """Re-attach carried decisions to the prompts of the new derivation.

    Returns how many prompts received any, and how many decisions made by hand did not find
    the prompt they were made for, so that none is lost without a message.
    """
    if not labels.made and not reviews.made:
        return 0, 0
    derived.create(output, *derived.MODEL_TABLES)
    carried = 0
    same: dict[int, int] = {}
    for key, prompts in _repeats(output).items():
        same |= _same_prompts(earlier.get(key, []), prompts)
    for prompt_id, profile, session, text, human in output.execute(
        f"SELECT id,profile,session,text,{derived.HUMAN} FROM prompts"
    ).fetchall():
        key, own = (profile, session, text), same.get(prompt_id)
        label = labels.choose(key, own, human)
        if label:
            output.execute("INSERT INTO relevance VALUES (?,?,?,?,?,?,?)", (prompt_id, *label.row))
        # A review made by hand counts whatever the label says, so a copy of one would count for
        # a prompt that a human did not label as an instruction.
        copies = not (label and label.by_hand and label.row[0] != "software_instruction")
        review = reviews.choose(key, own, human, copies=copies)
        if review:
            output.execute(
                "INSERT INTO extraction_reviews VALUES (?,?,?,?,?)", (prompt_id, *review.row)
            )
            output.executemany(
                "INSERT INTO guideline_occurrences VALUES (?,?)",
                [(prompt_id, theme) for theme in review.themes],
            )
        if label or review:
            carried += 1
    found = set(same.values())
    left_out = sum(
        decision.by_hand and made_for not in found
        for decisions in (labels, reviews)
        for made_for, decision in decisions.made.items()
    )
    return carried, left_out


def _confirm(output: sqlite3.Connection, prompt_id: int, record_id: int) -> None:
    """Settle a prompt of uncertain authorship that another record shows to be typed.

    A transcript with an attachment does not say who wrote the text beside it, but the
    history holds only what was entered at the prompt.
    """
    confirmed = output.execute(
        "UPDATE prompts SET authorship='human' WHERE id=? AND authorship='uncertain'", (prompt_id,)
    )
    if confirmed.rowcount:
        output.execute(
            "UPDATE occurrences SET decision='human',reason=reason||? "
            "WHERE prompt_id=? AND decision='uncertain'",
            (f"; confirmed by record {record_id}", prompt_id),
        )


def _turns(candidates: list[Candidate], decisions: dict[int, tuple[str, str]]) -> list[Turn]:
    """Group the records that can be a prompt with their copies, in the order of capture.

    If the copies disagree about the authorship, one that shows a typed prompt stands for all.
    """
    identities = _identities(candidates)
    turns: dict[tuple, Turn] = {}
    for candidate in sorted(
        candidates, key=lambda c: (decisions[c.record_id][0] != "human", c.record_id)
    ):
        if candidate.text and decisions[candidate.record_id][0] != "excluded":
            turn = Turn(candidate.text, _seconds(candidate.timestamp), [])
            turns.setdefault(identities[candidate.record_id], turn).members.append(candidate)
    return sorted(turns.values(), key=lambda turn: turn.members[0].record_id)


def _stands_for(entry: str, text: str) -> bool:
    """Tell whether a history entry with collapsed pasted text can be this prompt.

    The history of Claude Code shows a placeholder where the transcript holds what was
    pasted, so a placeholder stands for any text with as many lines as it names. Whether that
    number counts the lines or the breaks between them is not documented, so it may differ by
    one. The tags that the transcript puts around the text are not counted. The parts are
    searched one after another, which keeps the time linear for a long paste.
    """
    pieces = PASTED_TEXT.split(entry)
    typed, counts = pieces[::2], pieces[1::2]
    if not counts:
        return False
    first, *middle, last = typed
    position, end = len(first), len(text) - len(last)
    if position > end or not text.startswith(first) or not text.endswith(last):
        return False
    for part in middle:
        found = text.find(part, position, end)
        if found < 0:
            return False
        position = found + len(part)
    # A typed part may occur in the pasted text too, so only the total number of lines is sure.
    known = [int(count) for count in counts if count]
    lines = len(LINE_BREAK.findall(PASTE_TAGS.sub("", text)))
    pasted = lines - sum(len(LINE_BREAK.findall(part)) for part in typed)
    missing = sum(known) - pasted
    # A placeholder without a number may stand for any lines beyond those of the others.
    return missing <= len(known) and (missing >= -len(known) or len(known) < len(counts))


def _is_typed(entry: str, text: str) -> bool:
    """Tell whether a history entry shows that the prompt it was matched to was typed.

    A placeholder alone could stand for a generated text as well.
    """
    return entry == text or bool(PASTED_TEXT.sub("", entry).strip())


def _assign(costs: list[dict[Place, int]]) -> dict[Place, int]:
    """Give every row a place of its own at the lowest total cost, by the place.

    Each row needs a place that no other row can take. The rows are added one after another.
    The new row takes the free place with the lowest total cost, counting that the owner of a
    taken place has to move on to another one (the Hungarian method). The prices of the places
    keep what the earlier moves cost, so that a search ends close to the new row. The rows
    with the cheapest choice come first: in a long chain of repeated texts, where each could
    take the place of the next, only the few rows left over at the end move the others.
    """
    owners: dict[Place, int] = {}
    places: dict[int, Place] = {}
    prices: dict[Place, int] = {}
    spent: dict[int, int] = {}
    for new in sorted(range(len(costs)), key=lambda row: (min(costs[row].values()), row)):
        choices = costs[new]
        queue = [(cost + prices.get(place, 0), place, new) for place, cost in choices.items()]
        heapify(queue)
        reached: dict[Place, tuple[int, int]] = {}
        while True:
            total, place, row = heappop(queue)
            if place in reached:
                continue
            reached[place] = total, row
            if place not in owners:
                break
            owner = owners[place]
            for other, cost in costs[owner].items():
                if other not in reached:
                    moved = total - spent[owner] + cost + prices.get(other, 0)
                    heappush(queue, (moved, other, owner))
        spent[new] = total
        for passed, (cost, _) in reached.items():
            if passed in owners:
                prices[passed] = prices.get(passed, 0) + total - cost
                spent[owners[passed]] += total - cost
        while row != new:
            owners[place], places[row], place = row, place, places[row]
            row = reached[place][1]
        owners[place], places[row] = row, place
    return owners


def _matches(
    turns: list[Turn], prompts: dict[tuple[str, str, int], list[Prompt]]
) -> dict[int, Prompt]:
    """Match turns of one kind to the prompts they repeat, by the record id of each turn.

    Every prompt is matched once, so that a text typed twice within a minute keeps both
    prompts. As many turns as possible are matched, because a turn left over counts as one
    more prompt, and of all such matchings the one with the closest times is taken. The same
    text goes before a placeholder, which could stand for the prompt of another entry.
    """
    # Time and text decide between equal costs before the record id, which depends on the
    # order of capture.
    timed = sorted(
        (turn.when, turn.text, turn.members[0].record_id, turn)
        for turn in turns
        if turn.when is not None
    )
    # Each cost outweighs all smaller ones together: distances are at most a minute.
    unmatched = 60_000_000 * len(timed) + 1
    placeholder = (unmatched + 1) * len(timed)
    found: dict[Place, Prompt] = {}
    costs: list[dict[Place, int]] = []
    for number, (when, text, _, turn) in enumerate(timed):
        # The place for no prompt. Of two turns with equal costs the later one takes it.
        choices: dict[Place, int] = {(-math.inf, "", -number): placeholder + unmatched}
        minute = int(when // 60)
        history = turn.members[0].kind == "history"
        for member in turn.members:
            for near in (minute - 1, minute, minute + 1):
                for prompt in prompts.get((member.profile, member.session, near), ()):
                    distance = abs(when - prompt.when)
                    same = text == prompt.text
                    if distance <= 60 and (same or (history and _stands_for(text, prompt.text))):
                        place = prompt.when, prompt.text, prompt.id
                        found[place] = prompt
                        choices[place] = round(distance * 1_000_000) + placeholder * (not same)
        costs.append(choices)
    return {
        timed[number][2]: found[place] for place, number in _assign(costs).items() if place in found
    }


def _store_occurrence(
    output: sqlite3.Connection,
    candidate: Candidate,
    decision: str,
    reason: str,
    prompt_id: int | None,
) -> None:
    output.execute(
        "INSERT INTO occurrences VALUES (?,?,?,?,?,?,?)",
        (
            candidate.record_id,
            candidate.profile,
            candidate.session,
            candidate.kind,
            decision,
            reason,
            prompt_id,
        ),
    )


def _reconcile(
    output: sqlite3.Connection,
    candidates: list[Candidate],
    decisions: dict[int, tuple[str, str]],
) -> None:
    """Store every record, and one prompt for all records of the same typed text.

    Copies are grouped before the kinds of record are matched, because the other records of
    a turn may exist only in the session of one of its copies. The transcript comes first,
    so it is the primary record of a prompt whatever was captured first.
    """
    for candidate in candidates:
        decision, reason = decisions[candidate.record_id]
        if decision == "excluded" or not candidate.text:
            _store_occurrence(output, candidate, decision, reason, None)

    def priority(turn: Turn) -> int:
        return KIND_PRIORITY.get(turn.members[0].kind, 3)

    prompts: dict[tuple[str, str, int], list[Prompt]] = {}
    for _, group in groupby(sorted(_turns(candidates, decisions), key=priority), key=priority):
        turns = list(group)
        matched = _matches(turns, prompts)
        for turn in turns:
            first, *copies = turn.members
            decision, reason = decisions[first.record_id]
            prompt = matched.get(first.record_id)
            if prompt:
                prompt_id = prompt.id
                if decision == "human" and _is_typed(turn.text, prompt.text):
                    _confirm(output, prompt_id, first.record_id)
                decision = "duplicate"
                reason = f"same prompt as {prompt.kind} within 60 seconds"
            else:
                inserted = output.execute(
                    """INSERT INTO prompts(profile,session,timestamp,project,text,
                                           primary_record_id,authorship)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        first.profile,
                        first.session,
                        first.timestamp,
                        first.project,
                        turn.text,
                        first.record_id,
                        decision,
                    ),
                )
                prompt_id = cast(int, inserted.lastrowid)
                if turn.when is not None:
                    prompt = Prompt(prompt_id, first.kind, turn.when, turn.text)
                    for member in turn.members:
                        place = (member.profile, member.session, int(turn.when // 60))
                        prompts.setdefault(place, []).append(prompt)
            _store_occurrence(output, first, decision, reason, prompt_id)
            for copy in copies:
                reason = f"copy of record {first.record_id}"
                _store_occurrence(output, copy, "duplicate", reason, prompt_id)


def derive(
    source_path: Path,
    output_path: Path,
    watermark: int | None = None,
    *,
    carry_labels: bool = False,
) -> dict:
    """Replace a private derived database; the source is opened read-only.

    With carry_labels the model decisions of an earlier derivation are re-attached to
    prompts whose profile, session and text are unchanged, so a new watermark does not
    cost another full model run.
    """
    source_path = source_path.expanduser().resolve()
    output_path = output_path.expanduser().resolve()
    if source_path == output_path:
        raise ValueError("source and output paths must differ")
    source = connect_read_only(source_path)
    try:
        last_record = source.execute("SELECT COALESCE(MAX(id),0) FROM raw_records").fetchone()[0]
        if watermark is None:
            watermark = last_record
        if watermark < 0:
            raise ValueError("watermark must be nonnegative")
        if watermark > last_record:
            # Records captured later would fall below it, so it would not fix the input.
            raise ValueError(f"watermark {watermark} is beyond the last raw record {last_record}")
        session_origins = {}
        headers = source.execute(
            """SELECT s.label,r.data FROM raw_records r
               JOIN generations g ON g.id=r.generation_id
               JOIN files f ON f.id=g.file_id JOIN sources s ON s.id=f.source_id
               WHERE s.tool='codex' AND r.start_offset=0 AND r.id<=?""",
            (watermark,),
        )
        for profile, raw in headers:
            try:
                record = json.loads(raw)
            except ValueError, RecursionError:
                continue
            if not isinstance(record, dict) or record.get("type") != "session_meta":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or not payload.get("id"):
                continue
            origin = payload.get("source")
            if isinstance(origin, dict) and "subagent" in origin:
                session_origins[(profile, str(payload["id"]))] = "subagent"
            elif origin == "exec":
                session_origins[(profile, str(payload["id"]))] = "exec"
        output_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        output = sqlite3.connect(output_path)
        try:
            # Checked before anything is written: the derivation replaces tables, and those of
            # another application may have the same names.
            tables = {row[0] for row in output.execute("SELECT name FROM sqlite_master")}
            if "raw_records" in tables:
                raise ValueError(f"{output_path} holds captured records, not a derived corpus")
            if tables and "corpus_runs" not in tables:
                raise ValueError(f"{output_path} is not a derived corpus")
            output_path.chmod(0o600)
            output.execute("PRAGMA foreign_keys=ON")
            previous = _previous_decisions(output) if carry_labels else None
            output.executescript(SCHEMA)
            with output:
                # sqlite3 opens its implicit transaction only at the first DELETE, so the
                # drops below would commit on their own and a later failure would lose the
                # model work. Begin explicitly so the whole replacement is one transaction.
                output.execute("BEGIN")
                # Derived labels are tied to prompt IDs and this exact watermark.
                output.execute("DROP TABLE IF EXISTS guideline_occurrences")
                output.execute("DROP TABLE IF EXISTS extraction_reviews")
                output.execute("DROP TABLE IF EXISTS recall_candidates")
                output.execute("DROP TABLE IF EXISTS relevance")
                output.execute("DELETE FROM occurrences")
                output.execute("DELETE FROM prompts")
                output.execute("DELETE FROM corpus_runs")
                output.execute(
                    "INSERT INTO corpus_runs(source_path,watermark,parser_version,created_at) "
                    "VALUES (?,?,?,?)",
                    (str(source_path), watermark, PARSER_VERSION, utc_now()),
                )
                rows = source.execute(
                    """SELECT r.id,s.label,s.tool,x.source_session_id,m.kind,m.timestamp,
                              COALESCE(m.project,x.project),m.text,
                              CASE WHEN s.tool='claude' AND m.kind='user' THEN r.data END,
                              r.generation_id,r.digest,m.source_message_id
                       FROM messages m JOIN raw_records r ON r.id=m.record_id
                       JOIN sessions x ON x.id=m.session_id
                       JOIN sources s ON s.id=x.source_id
                       WHERE m.role='user' AND r.id<=?""",
                    (watermark,),
                )
                candidates = []
                decisions = {}
                for row in rows:
                    record_id, profile, tool, session, kind, stamp, project, text, raw = row[:9]
                    candidate = Candidate(
                        record_id,
                        profile,
                        tool,
                        session,
                        kind,
                        stamp,
                        project,
                        text,
                        session_origins.get((profile, session)),
                        *row[9:],
                    )
                    candidates.append(candidate)
                    decisions[record_id] = _decision(candidate, raw)
                _reconcile(output, candidates, decisions)
                carried, left_out = _carry(output, *previous) if previous else (0, 0)
            return {
                "watermark": watermark,
                "parser_version": PARSER_VERSION,
                "carried_decisions": carried,
                **({"manual_decisions_left_out": left_out} if carry_labels else {}),
                "occurrences": output.execute(
                    "SELECT decision,COUNT(*) FROM occurrences GROUP BY decision ORDER BY decision"
                ).fetchall(),
                "prompts": output.execute(
                    "SELECT authorship,COUNT(*) FROM prompts "
                    "GROUP BY authorship ORDER BY authorship"
                ).fetchall(),
            }
        finally:
            output.close()
    finally:
        source.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="recurrence-ranger-corpus", description=__doc__)
    parser.add_argument("source", type=Path, help="captured SQLite database or fixed backup")
    parser.add_argument("output", type=Path, help="private derived SQLite database")
    parser.add_argument("--watermark", type=int)
    parser.add_argument(
        "--carry-labels",
        action="store_true",
        help="keep model decisions for prompts whose profile, session and text are unchanged",
    )
    args = parser.parse_args(argv)
    return stages.report_outcome(
        parser.prog,
        lambda: derive(args.source, args.output, args.watermark, carry_labels=args.carry_labels),
    )


if __name__ == "__main__":
    raise SystemExit(main())
