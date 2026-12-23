"""Transactional, bounded incremental capture of complete JSONL records."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast

from recurrence_ranger.normalize import (
    PARSER_VERSION,
    Message,
    codex_session_project,
    parse_record,
)
from recurrence_ranger.sources import Source, conversation_files, printable
from recurrence_ranger.store import Store, utc_now

MAX_RECORD_BYTES = 256 * 1024 * 1024
SAMPLE_BYTES = 256

# id, number, device, inode, checkpoint, fingerprint, last size, last mtime
Generation = tuple[int, int, int, int, int, str, int, int]


@dataclass
class ScanResult:
    files: int = 0
    records: int = 0
    bytes: int = 0
    errors: int = 0
    pending: int = 0
    # How many files wait for a scan, including those beyond the bound of this cycle.
    needed: int = 0


def _identity(stat: os.stat_result) -> tuple[int, int]:
    """Return device and inode as SQLite can store them.

    Both are unsigned 64-bit numbers, while an SQLite integer is signed. Values from 2^63 on
    become negative; all others stay as they are.
    """
    device, inode = (
        number - 2**64 if number >= 2**63 else number for number in (stat.st_dev, stat.st_ino)
    )
    return device, inode


def _fingerprint(handle: BinaryIO, offset: int) -> str:
    """Sample the committed prefix; this detects common rewrites, not every edit."""
    if not offset:
        return ""
    digest = hashlib.blake2s()
    digest.update(offset.to_bytes(8, "big"))
    positions = {0, max(0, offset // 2 - SAMPLE_BYTES // 2), max(0, offset - SAMPLE_BYTES)}
    for pos in sorted(positions):
        handle.seek(pos)
        digest.update(pos.to_bytes(8, "big"))
        digest.update(handle.read(min(SAMPLE_BYTES, offset - pos)))
    return digest.hexdigest()


class Collector:
    def __init__(self, store: Store, *, file_budget: int = 8 * 1024 * 1024):
        self.store = store
        self.file_budget = file_budget
        self._historical_cursor = 0
        # Files whose last scan failed, numbered in the order of these scans.
        self._failed: dict[Path, int] = {}
        self._failures = 0

    def _source(self, source: Source) -> None:
        db = self.store.db
        db.execute(
            """
          INSERT INTO sources VALUES (?,?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET home=excluded.home,available=excluded.available,
          last_seen=excluded.last_seen,
          -- The label is the profile name in every derived corpus. A run without the manifest
          -- must not replace the configured name with one guessed from the directory.
          label=CASE WHEN sources.origin='manifest' AND excluded.origin<>'manifest'
                     THEN sources.label ELSE excluded.label END,
          origin=CASE WHEN sources.origin='manifest' THEN sources.origin
                      ELSE excluded.origin END
        """,
            (
                source.id,
                source.tool,
                source.label,
                printable(source.home),
                source.origin,
                int(source.exists),
                utc_now(),
            ),
        )
        db.execute(
            "INSERT OR IGNORE INTO source_aliases VALUES (?,?,?)",
            (source.id, printable(source.home), source.origin),
        )
        for alias in source.aliases:
            db.execute(
                "INSERT OR IGNORE INTO source_aliases VALUES (?,?,?)",
                (source.id, alias, "discovered alias"),
            )

    def _error(self, source: Source, path: Path, stage: str, detail: str) -> None:
        place = printable(path)
        with self.store.db:
            existing = self.store.db.execute(
                "SELECT id FROM errors WHERE source_id=? AND path=? AND stage=? "
                "AND resolved_at IS NULL",
                (source.id, place, stage),
            ).fetchone()
            if not existing:
                self.store.db.execute(
                    "INSERT INTO errors(source_id,path,stage,detail,created_at) VALUES (?,?,?,?,?)",
                    (source.id, place, stage, detail[:500], utc_now()),
                )

    def _file_row(self, source: Source, path: Path) -> tuple[int, Generation | None]:
        db = self.store.db
        resolved = printable(path.resolve())
        db.execute(
            """
          INSERT INTO files(source_id,path,last_seen) VALUES (?,?,?)
          ON CONFLICT(path) DO UPDATE SET last_seen=excluded.last_seen,missing=0
        """,
            (source.id, resolved, utc_now()),
        )
        file_id = db.execute("SELECT id FROM files WHERE path=?", (resolved,)).fetchone()[0]
        db.execute("INSERT OR IGNORE INTO file_aliases VALUES (?,?)", (file_id, printable(path)))
        generation = db.execute(
            """
          SELECT g.id,g.number,g.device,g.inode,g.checkpoint,g.fingerprint,
                 g.last_size,g.last_mtime_ns
          FROM files f JOIN generations g ON g.id=f.current_generation
          WHERE f.id=?
        """,
            (file_id,),
        ).fetchone()
        return file_id, generation

    def _new_generation(
        self, file_id: int, previous: Generation | None, stat: os.stat_result, reason: str
    ) -> Generation:
        db = self.store.db
        number = previous[1] + 1 if previous else 1
        device, inode = _identity(stat)
        if previous:
            db.execute(
                "UPDATE pending_fragments SET status='abandoned' "
                "WHERE generation_id=? AND status='pending'",
                (previous[0],),
            )
        cursor = db.execute(
            """
          INSERT INTO generations(file_id,number,device,inode,reason,created_at,
                                  last_size,last_mtime_ns)
          VALUES (?,?,?,?,?,?,?,?)
        """,
            (
                file_id,
                number,
                device,
                inode,
                reason,
                utc_now(),
                stat.st_size,
                stat.st_mtime_ns,
            ),
        )
        generation_id = cast(int, cursor.lastrowid)
        db.execute("UPDATE files SET current_generation=? WHERE id=?", (generation_id, file_id))
        return (
            generation_id,
            number,
            device,
            inode,
            0,
            "",
            stat.st_size,
            stat.st_mtime_ns,
        )

    def _checkpoint(
        self, handle: BinaryIO, stat: os.stat_result, generation_id: int, offset: int
    ) -> None:
        self.store.db.execute(
            "UPDATE generations SET checkpoint=?,fingerprint=?,last_size=?,last_mtime_ns=? "
            "WHERE id=?",
            (offset, _fingerprint(handle, offset), stat.st_size, stat.st_mtime_ns, generation_id),
        )

    def _drop_completed_tail(self, generation_id: int) -> None:
        """Forget a tail once a record begins with it.

        Also an abandoned one: its file was gone for a while and came back.
        """
        self.store.db.execute(
            """
          DELETE FROM pending_fragments AS p WHERE generation_id=? AND EXISTS (
            SELECT 1 FROM raw_records r WHERE r.generation_id=p.generation_id
            AND r.start_offset=p.start_offset
            AND substr(r.data,1,length(p.data))=p.data)
        """,
            (generation_id,),
        )

    def _holds_other_tail(self, generation_id: int, start: int, tail: bytes) -> bool:
        """Tell whether storing this tail would replace bytes that exist nowhere else."""
        self._drop_completed_tail(generation_id)
        stored = self.store.db.execute(
            "SELECT start_offset,data FROM pending_fragments WHERE generation_id=?",
            (generation_id,),
        ).fetchone()
        return bool(stored) and not (stored[0] == start and tail.startswith(stored[1]))

    def scan_file(self, source: Source, path: Path, *, budget: int | None = None) -> ScanResult:
        """Capture one file up to a byte budget, finishing each complete line."""
        result = ScanResult(files=1)
        budget = budget or self.file_budget
        # One scan is one transaction, so its records share one capture time, and a session
        # row needs to be written only once per scan rather than once per message.
        now = utc_now()
        sessions: dict[str, tuple[int, bool]] = {}
        # A record without a session of its own is filed under the name of its file.
        named = Path(printable(path))
        oversized = None
        try:
            with path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                with self.store.db:
                    self._source(source)
                    file_id, generation = self._file_row(source, path)
                    if generation is None:
                        generation = self._new_generation(file_id, None, stat, "first observation")
                    else:
                        if _identity(stat) != (generation[2], generation[3]):
                            reason = "replacement"
                        elif stat.st_size < generation[4]:
                            reason = "truncation"
                        elif _fingerprint(handle, generation[4]) != generation[5]:
                            reason = "committed prefix changed"
                        else:
                            reason = ""
                        if reason:
                            generation = self._new_generation(file_id, generation, stat, reason)
                    generation_id, offset = generation[0], generation[4]
                    handle.seek(offset)
                    while handle.tell() < stat.st_size:
                        start = handle.tell()
                        limit = min(stat.st_size - start, MAX_RECORD_BYTES + 1)
                        line = handle.readline(limit)
                        if len(line) > MAX_RECORD_BYTES:
                            # The records before it are complete and are kept.
                            oversized = f"record exceeds {MAX_RECORD_BYTES} bytes at {start}"
                            break
                        if not line.endswith(b"\n"):
                            if self._holds_other_tail(generation_id, start, line):
                                # A generation has room for one tail, and the earlier one was
                                # cut off. It stays there, and the file as it is now is read
                                # from its start into a generation of its own.
                                self._checkpoint(handle, stat, generation_id, offset)
                                generation = self._new_generation(
                                    file_id, generation, stat, "incomplete tail replaced"
                                )
                                generation_id, offset = generation[0], generation[4]
                                handle.seek(offset)
                                continue
                            self.store.db.execute(
                                """
                              INSERT INTO pending_fragments VALUES (?,?,?,?,?)
                              ON CONFLICT(generation_id) DO UPDATE SET
                                start_offset=excluded.start_offset,data=excluded.data,
                                status='pending',observed_at=excluded.observed_at
                            """,
                                (generation_id, start, line, "pending", now),
                            )
                            result.pending += 1
                            break
                        end = handle.tell()
                        status, error, message = parse_record(source.tool, named, line)
                        digest = hashlib.blake2s(line).hexdigest()
                        cursor = self.store.db.execute(
                            """
                          INSERT OR IGNORE INTO raw_records
                            (generation_id,start_offset,end_offset,data,digest,captured_at,
                             parse_status,parse_error,parser_version)
                          VALUES (?,?,?,?,?,?,?,?,?)
                        """,
                            (
                                generation_id,
                                start,
                                end,
                                line,
                                digest,
                                now,
                                status,
                                error,
                                PARSER_VERSION,
                            ),
                        )
                        record_id = cast(int, cursor.lastrowid)
                        if (
                            cursor.rowcount
                            and source.tool == "codex"
                            and b'"session_meta"' in line[:256]
                        ):
                            metadata = codex_session_project(named, line)
                            if metadata:
                                self._session_project(source, *metadata)
                        if cursor.rowcount and message:
                            self._message(record_id, source, message, now, sessions)
                        if cursor.rowcount:
                            result.records += 1
                        result.bytes += len(line)
                        offset = end
                        if result.bytes >= budget:
                            break
                    self._checkpoint(handle, stat, generation_id, offset)
                    self._drop_completed_tail(generation_id)
                    # Any other tail was cut off or written over, unless it is the incomplete
                    # line this scan stopped at.
                    stopped = bool(result.pending or oversized)
                    self.store.db.execute(
                        "UPDATE pending_fragments SET status='abandoned' WHERE generation_id=? "
                        "AND status='pending' AND NOT (start_offset=? AND ?)",
                        (generation_id, offset, stopped),
                    )
                    if not oversized:
                        self.store.db.execute(
                            "UPDATE errors SET resolved_at=? WHERE "
                            "source_id=? AND path=? AND stage='capture' "
                            "AND resolved_at IS NULL",
                            (now, source.id, printable(path)),
                        )
            if oversized:
                result.errors = 1
                self._error(source, path, "capture", oversized)
        except (OSError, ValueError, sqlite3.Error) as error:
            # The transaction rolled back, so nothing counted so far was captured. Reporting it
            # would look like progress and keep a stalled backfill running forever.
            result = ScanResult(files=1, errors=1)
            try:
                self._error(source, path, "capture", str(error))
            except sqlite3.Error:
                # The caller still receives an error when the database itself cannot write.
                pass
        return result

    def _message(
        self,
        record_id: int,
        source: Source,
        message: Message,
        now: str,
        sessions: dict[str, tuple[int, bool]],
    ) -> None:
        db = self.store.db
        cached = sessions.get(message.session)
        # The upsert only ever fills a missing project, so it can be skipped once the
        # session has one or when this message brings none.
        if cached and (cached[1] or message.project is None):
            session_id = cached[0]
        else:
            db.execute(
                """
              INSERT INTO sessions(source_id,source_session_id,project,first_seen)
              VALUES (?,?,?,?) ON CONFLICT(source_id,source_session_id) DO UPDATE SET
              project=COALESCE(sessions.project,excluded.project)
            """,
                (source.id, message.session, message.project, now),
            )
            session_id, has_project = db.execute(
                "SELECT id,project IS NOT NULL FROM sessions "
                "WHERE source_id=? AND source_session_id=?",
                (source.id, message.session),
            ).fetchone()
            sessions[message.session] = (session_id, bool(has_project))
        db.execute(
            """
          INSERT INTO messages(record_id,session_id,source_message_id,role,kind,
                               timestamp,project,text,parent_id)
          VALUES (?,?,?,?,?,?,?,?,?)
        """,
            (
                record_id,
                session_id,
                message.source_message_id,
                message.role,
                message.kind,
                message.timestamp,
                message.project,
                message.text,
                message.parent_id,
            ),
        )
        db.executemany(
            "INSERT INTO content_blocks VALUES (?,?,?,?,?)",
            [
                (record_id, index, block.kind, block.text, block.data_json)
                for index, block in enumerate(message.blocks)
            ],
        )

    def _session_project(self, source: Source, session: str, project: str) -> None:
        self.store.db.execute(
            """
          INSERT INTO sessions(source_id,source_session_id,project,first_seen)
          VALUES (?,?,?,?) ON CONFLICT(source_id,source_session_id) DO UPDATE SET
          project=excluded.project
        """,
            (source.id, session, project, utc_now()),
        )

    def scan_once(self, sources: list[Source], *, max_files: int = 32) -> ScanResult:
        """Interleave changed active files with older backfill files."""
        result = ScanResult()
        paths: list[tuple[Source, Path, str, os.stat_result]] = []
        # What could not be looked at in this cycle: nothing is known about files below it.
        blocked: set[tuple[str, str]] = set()

        def failed(source: Source, stage: str, path: Path, error: OSError) -> None:
            self._error(source, path, stage, str(error))
            result.errors += 1
            blocked.update((source.id, printable(place)) for place in (path, path.resolve()))

        for source in sources:
            with self.store.db:
                self._source(source)
            if not source.exists:
                continue
            unreadable: list[OSError] = []
            files = conversation_files(source, unreadable.append)
            for failure in unreadable:
                failed(source, "walk", Path(failure.filename), failure)
            for path in files:
                try:
                    paths.append((source, path, printable(path.resolve()), path.stat()))
                except OSError as error:
                    # A file deleted since the directory was listed is no failure.
                    if path.is_symlink() or not isinstance(error, FileNotFoundError):
                        failed(source, "stat", path, error)
        observed = {resolved for _, _, resolved, _ in paths}
        available = {source.id for source in sources if source.exists}

        def unknown(source_id: str, path: str) -> bool:
            """Tell whether this cycle could not find out if the file still exists."""
            return source_id not in available or any(
                (source_id, str(place)) in blocked for place in (Path(path), *Path(path).parents)
            )

        with self.store.db:
            for file_id, source_id, path, generation_id, missing in self.store.db.execute(
                "SELECT id,source_id,path,current_generation,missing FROM files"
            ).fetchall():
                if not missing and path not in observed and not unknown(source_id, path):
                    self.store.db.execute("UPDATE files SET missing=1 WHERE id=?", (file_id,))
                    if generation_id:
                        self.store.db.execute(
                            "UPDATE pending_fragments SET status='abandoned' "
                            "WHERE generation_id=? AND status='pending'",
                            (generation_id,),
                        )
            # An open error describes a present problem. A file that can be looked at again,
            # or that is gone, has none; a failed capture ends with a successful one.
            present = {(source.id, printable(path)) for source, path, _, _ in paths}
            for error_id, source_id, path, stage in self.store.db.execute(
                "SELECT id,source_id,path,stage FROM errors WHERE resolved_at IS NULL"
            ).fetchall():
                failing = stage == "capture" and (source_id, path) in present
                if not failing and not unknown(source_id, path):
                    self.store.db.execute(
                        "UPDATE errors SET resolved_at=? WHERE id=?", (utc_now(), error_id)
                    )
        rows = self.store.db.execute("""
          SELECT f.path,g.checkpoint,g.last_size,g.last_mtime_ns,p.status,f.missing
          FROM files f LEFT JOIN generations g ON g.id=f.current_generation
          LEFT JOIN pending_fragments p ON p.generation_id=g.id
        """).fetchall()
        known = {row[0]: row[1:] for row in rows}
        needed = []
        for source, path, resolved, stat in paths:
            state = known.get(resolved)
            if not state or state[4] or state[1] != stat.st_size or state[2] != stat.st_mtime_ns:
                needed.append((source, path, stat))
            elif state[0] < stat.st_size and state[3] != "pending":
                needed.append((source, path, stat))
        result.needed = len(needed)
        # Newest first, but files that failed wait behind the others and take turns there, so
        # they cannot hold up one that can be read.
        recent = sorted(
            (row for row in needed if time.time() - row[2].st_mtime < 3600),
            key=lambda row: (self._failed.get(row[1], 0), -row[2].st_mtime),
        )
        historical = sorted(
            (row for row in needed if time.time() - row[2].st_mtime >= 3600),
            key=lambda row: str(row[1]),
        )
        if historical:
            cursor = self._historical_cursor % len(historical)
            historical = historical[cursor:] + historical[:cursor]
            self._historical_cursor += max(1, max_files // 2)
        recent_quota = max(1, max_files // 2) if historical else max_files
        selected = recent[:recent_quota] + historical[: max_files - min(len(recent), recent_quota)]
        selected += recent[recent_quota : recent_quota + max_files - len(selected)]
        if max_files == 1 and needed:
            # Both groups share this place, so a failed file waits behind those of either one.
            selected = [min(recent + historical, key=lambda row: self._failed.get(row[1], 0))]
        for source, path, _ in selected:
            one = self.scan_file(source, path)
            self._failed.pop(path, None)
            if one.errors and not one.records:
                self._failures += 1
                self._failed[path] = self._failures
            result.files += one.files
            result.records += one.records
            result.bytes += one.bytes
            result.errors += one.errors
            result.pending += one.pending
        return result
