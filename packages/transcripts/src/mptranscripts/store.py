"""Derived transcript search and a read-only source port."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
import errno
import heapq
import json
import os
import re
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

from mpcore.fs import sha256_hex, stat_passive
from mpcore.sqlite import Migration, SqliteStore

from mpcore.scoped_fs import (
    file_snapshot as _file_snapshot,
    fts_literal as _fts_literal,
    open_scoped_regular as _open_regular,
    open_scoped_root as _open_root,
    read_scoped_asset as _read_scoped_asset,
)
from .preview import PreviewMatcher
from .rows import (
    _QUEUED_NEEDLE, TranscriptTurn, _instant, is_own_words, _project, _queued_prompt, _record_id, _sent_again,
)
from .sessions import _LEGACY_EXPLAIN_CWD, SessionLocator, encode_project_dir, head_cwd, tail_titles
from .tail import TailScanResult, _decode_record, _read_window, _scan_jsonl, scan_tail_jsonl

_SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, path TEXT NOT NULL, dev INTEGER NOT NULL,
    ino INTEGER NOT NULL, size INTEGER NOT NULL, offset INTEGER NOT NULL
);
CREATE TABLE turns (
    rowid INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_id TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL,
    start INTEGER NOT NULL, length INTEGER NOT NULL,
    UNIQUE (session_id, turn_id)
);
CREATE INDEX turns_by_position ON turns(session_id, start);
CREATE VIRTUAL TABLE turn_search USING fts5(text, content='turns', content_rowid='rowid');
CREATE TRIGGER turn_added AFTER INSERT ON turns BEGIN
    INSERT INTO turn_search(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER turn_removed AFTER DELETE ON turns BEGIN
    INSERT INTO turn_search(turn_search, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
"""
_ATTESTATION_SCHEMA = """
ALTER TABLE sessions ADD COLUMN boundary_digest TEXT;
ALTER TABLE sessions ADD COLUMN boundary_length INTEGER NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN mtime INTEGER;
ALTER TABLE sessions ADD COLUMN ctime INTEGER;
ALTER TABLE sessions ADD COLUMN lossless INTEGER NOT NULL DEFAULT 0;
ALTER TABLE turns ADD COLUMN record_digest TEXT;
CREATE TABLE seen_turns (
    session_id TEXT NOT NULL REFERENCES sessions(id), turn_id TEXT NOT NULL,
    ambiguous INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (session_id, turn_id)
) WITHOUT ROWID;
DELETE FROM turns;
UPDATE sessions SET offset = 0;
"""
_PREVIEW_SCHEMA = """
CREATE TABLE session_preview_refs (
    session_id TEXT NOT NULL REFERENCES sessions(id),
    path TEXT NOT NULL,
    PRIMARY KEY (session_id, path)
) WITHOUT ROWID;
CREATE TABLE session_preview_cwds (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    cwd TEXT NOT NULL
) WITHOUT ROWID;
"""
# Kept apart from ``turns``, with a cursor of its own: other readers share those rows and their offsets, and a
# process still running an older version may advance or reset them without knowing about queued prompts.
_QUEUED_SCHEMA = """
CREATE TABLE queued_scans (
    id TEXT PRIMARY KEY REFERENCES sessions(id), path TEXT NOT NULL, dev INTEGER NOT NULL,
    ino INTEGER NOT NULL, size INTEGER NOT NULL, offset INTEGER NOT NULL,
    boundary_digest TEXT, boundary_length INTEGER NOT NULL, mtime INTEGER, ctime INTEGER
);
CREATE TABLE queued_prompts (
    session_id TEXT NOT NULL REFERENCES sessions(id), turn_id TEXT NOT NULL, text TEXT NOT NULL,
    start INTEGER NOT NULL, length INTEGER NOT NULL, PRIMARY KEY (session_id, turn_id)
) WITHOUT ROWID;
"""
_MAX_PAGE = 200
_REFRESH_BYTES = 8 * 1024 * 1024
_REFRESH_RECORDS = 20000
_REFRESH_ROUNDS = 1024
_OVERSIZED_DECODE_CAP = 64 * 1024 * 1024
_OVERSIZED_SCAN_CHUNK = 64 * 1024
_OVERSIZED_BOUNDARY_BYTES = 256
_UNAVAILABLE_SOURCE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EISDIR})
_PREVIEW_FILE_TOOLS = {
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "Grep": "path",
}
_PREVIEW_MAX_SESSIONS = 128
_SNIPPET_CHARS = 240
_SNIPPET_LEAD = 80
# Rows are only nearly in time order: steps back of up to 15 hours occur in real transcripts.
_MAX_DISORDER_S = 86400.0


@dataclass(frozen=True, slots=True)
class TranscriptHit:
    """One message found across sessions.

    ``position`` counts the turns before it, so ``get_turns(session_id, offset=max(0, position - 2), limit=5)``
    returns the message with its neighbours. ``own`` tells the user's words from machine-written user rows.
    A ``queued`` message was sent while Claude was working. It is not a turn itself: ``position`` is the turn
    that follows it.
    """

    session_id: str
    project: str
    turn_id: str
    position: int
    timestamp: str
    role: str
    own: bool
    snippet: str
    queued: bool = False


class TranscriptPort(Protocol):
    """Read-only transcript access; exact lookups can attest source witnesses."""

    def tail_session(
        self, session_id: str, *, max_bytes: int = 65536, max_records: int = 200,
        resume: TailScanResult | None = None,
    ) -> TailScanResult | None: ...

    def get_turns(
        self, session_id: str, *, offset: int = 0, limit: int = 50, turn_id: str | None = None,
    ) -> tuple[TranscriptTurn, ...]: ...

    def read_asset(self, rel_path: str) -> bytes: ...


def _snippet(text: str, match: re.Match[str]) -> str:
    start = max(0, match.start() - _SNIPPET_LEAD)
    end = max(start + _SNIPPET_CHARS, match.end())
    return ("…" if start else "") + " ".join(text[start:end].split()) + ("…" if end < len(text) else "")


def _read_record(path: str, start: int, length: int) -> dict[str, Any] | None:
    """Decode the single JSONL row at an indexed span, or None when the file no longer has it."""
    try:
        fd = _open_regular(path)
    except (OSError, ValueError):
        return None
    try:
        return _decode_record(_read_window(fd, start, start + length))
    except OSError:
        return None
    finally:
        os.close(fd)


def _page_limit(offset: int, limit: int) -> int:
    if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or limit < 1:
        raise ValueError("Invalid transcript pagination")
    return min(limit, _MAX_PAGE)


def _cursor_current(known: sqlite3.Row | None, path: Path, info: os.stat_result) -> bool:
    return (
        known is not None and known["path"] == str(path.absolute()) and stat.S_ISREG(info.st_mode)
        and known["offset"] == info.st_size
        and tuple(known[key] for key in ("dev", "ino", "size", "mtime", "ctime")) == _file_snapshot(info)
    )


def _source_matches(known: sqlite3.Row, info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode) and info.st_dev == known["dev"]
        and info.st_ino == known["ino"] and info.st_size >= known["size"]
    )


def _attest(row: sqlite3.Row, fd: int, before: os.stat_result, turn: TranscriptTurn) -> TranscriptTurn:
    snapshot = _file_snapshot(before)
    if not row["lossless"] or row["offset"] != row["size"] or snapshot != (
        row["dev"], row["ino"], row["size"], row["mtime"], row["ctime"],
    ):
        return turn
    start, length = row["start"], row["length"]
    if start and os.pread(fd, 1, start - 1) != b"\n":
        return turn
    raw = _read_window(fd, start, start + length)
    if not raw.endswith(b"\n") or len(raw) != length or sha256_hex(raw) != row["record_digest"]:
        return turn
    record = _decode_record(raw[:-1])
    if record is not None and _record_id(record) == turn.turn_id:
        projected = _project(record, turn.session_id, turn.turn_id)
        if projected == replace(turn, verified=True) and _file_snapshot(os.fstat(fd)) == snapshot:
            return projected
    return turn


class _IndexBudgetExpired(Exception):
    """Stop indexing without committing an incomplete window."""


def _scan_oversized_line(
    source: str,
    start_offset: int,
    incarnation: tuple[int, int, int],
    *,
    max_bytes: int,
    deadline: float,
) -> tuple[dict[str, Any] | None, tuple[int, int, str] | None, int, str | None, int, bool]:
    """Stream one newline-delimited JSONL line that exceeded ``max_bytes``.

    Returns ``(record, span, next_offset, boundary_digest, boundary_length, lossless_line)``.
    If the line ends with ``\\n`` and its identity can be decoded within ``_OVERSIZED_DECODE_CAP``,
    ``lossless_line`` is True so ``sessions.lossless`` is not poisoned by a single large line.
    """
    fd = _open_regular(source)
    try:
        info = os.fstat(fd)
        dev, ino, size = info.st_dev, info.st_ino, info.st_size
        if (dev, ino) != incarnation[:2] or start_offset >= size:
            return None, None, start_offset, None, 0, False
        pos = start_offset
        chunks: list[bytes] = []
        buffered = 0
        exceeded_decode = False
        tail_buf = b""
        newline_end: int | None = None
        while pos < size:
            if time.monotonic() >= deadline:
                raise _IndexBudgetExpired
            chunk = os.pread(fd, min(_OVERSIZED_SCAN_CHUNK, size - pos), pos)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl >= 0:
                piece = chunk[: nl + 1]
                pos += len(piece)
                newline_end = pos
                tail_buf = (tail_buf + piece)[-_OVERSIZED_BOUNDARY_BYTES:]
                if not exceeded_decode:
                    if buffered + len(piece) <= _OVERSIZED_DECODE_CAP:
                        chunks.append(piece)
                        buffered += len(piece)
                    else:
                        exceeded_decode = True
                        chunks.clear()
                break
            pos += len(chunk)
            tail_buf = (tail_buf + chunk)[-_OVERSIZED_BOUNDARY_BYTES:]
            if not exceeded_decode:
                if buffered + len(chunk) <= _OVERSIZED_DECODE_CAP:
                    chunks.append(chunk)
                    buffered += len(chunk)
                else:
                    exceeded_decode = True
                    chunks.clear()
        if newline_end is None:
            # Unterminated line at EOF: stay at start_offset so a later append completes it.
            anchor_len = min(_OVERSIZED_BOUNDARY_BYTES, max(1, max_bytes // 8), start_offset)
            if anchor_len > 0:
                anchor = _read_window(fd, start_offset - anchor_len, start_offset)
                return None, None, start_offset, sha256_hex(anchor), len(anchor), True
            return None, None, start_offset, None, 0, True
        anchor_len = min(_OVERSIZED_BOUNDARY_BYTES, max(1, max_bytes // 8), len(tail_buf))
        anchor = tail_buf[-anchor_len:] if anchor_len else b""
        b_digest = sha256_hex(anchor) if anchor else None
        b_len = len(anchor)
        if exceeded_decode:
            return None, None, newline_end, b_digest, b_len, False
        raw_line = b"".join(chunks)
        record = _decode_record(raw_line[:-1])
        span = (start_offset, len(raw_line), sha256_hex(raw_line)) if record is not None else None
        return record, span, newline_end, b_digest, b_len, True
    finally:
        os.close(fd)


def _scan_window(
    source: str, known: sqlite3.Row | None, *, max_bytes: int, max_records: int, needle: bytes = b"",
    deadline: float = float("inf"),
) -> TailScanResult:
    """Read the window after a stored cursor row; ``reset`` marks a replaced file that is read from its start."""
    resume = None
    if known is not None and known["path"] == source:
        resume = TailScanResult(
            (known["dev"], known["ino"], known["size"]), (), known["offset"], False, 0,
            boundary_digest=known["boundary_digest"], boundary_length=known["boundary_length"],
            _times=(known["mtime"], known["ctime"]),
        )
    result = _scan_jsonl(
        source, max_bytes=max_bytes, max_records=max_records, resume=resume, from_end=False, needle=needle,
    )
    if known is not None and (resume is None or result.reset):
        result = replace(result, reset=True)
    if result.truncated and not result.records:
        line_start = 0 if (resume is None or result.reset) else resume.next_offset
        rec, span, next_off, b_digest, b_len, lossless_line = _scan_oversized_line(
            source, line_start, result.incarnation, max_bytes=max_bytes, deadline=deadline,
        )
        if lossless_line:
            result = replace(
                result,
                records=(rec,) if rec is not None else (),
                _spans=(span,) if span is not None else (),
                next_offset=next_off,
                truncated=False,
                omitted_bytes=0,
                boundary_digest=b_digest,
                boundary_length=b_len,
            )
    return result


def _extract_referenced_paths(records: tuple[dict[str, Any], ...]) -> set[str]:
    """Extract referenced file paths and session cwds from transcript tool_use records."""
    paths: set[str] = set()
    cwd = ""
    for record in records:
        if not cwd and isinstance(record.get("cwd"), str) and record["cwd"].strip():
            cwd = record["cwd"].strip()
        msg = record.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            field = _PREVIEW_FILE_TOOLS.get(str(block.get("name") or ""))
            if not field:
                continue
            inp = block.get("input")
            raw = inp.get(field) if isinstance(inp, dict) else None
            if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or len(raw) > 4096:
                continue
            val = raw.strip()
            if os.path.isabs(val):
                paths.add(val)
            elif cwd:
                paths.add(os.path.join(cwd, val))
    return paths


class TranscriptStore:
    """Index bounded increments from local JSONL sources.

    With a SessionLocator, sessions are discovered under the Claude projects root and
    every lookup first catches the derived index up with the transcript file.
    """

    def __init__(
        self, db_path: Path | str, asset_root: Path | str, *, locator: SessionLocator | None = None,
    ) -> None:
        self._asset_lock = Lock()
        self._asset_fd: int | None = _open_root(asset_root)
        self._locator = locator
        self._preview = PreviewMatcher()
        self._preview_paths: dict[str, set[str]] = {}
        self._preview_cwds: dict[str, str] = {}
        self._preview_lock = Lock()
        self._preview_revision = 0  # Same-connection commits do not change PRAGMA data_version.
        self._preview_stamp: tuple[int, int] | None = None
        try:
            self._store = SqliteStore(db_path, (
                Migration(1, "transcripts", _SCHEMA),
                Migration(2, "transcript_attestation", _ATTESTATION_SCHEMA),
                Migration(3, "transcript_preview", _PREVIEW_SCHEMA),
                Migration(4, "transcript_queued_prompts", _QUEUED_SCHEMA),
            ))
        except BaseException:
            os.close(self._asset_fd)
            raise
        self._hydrate_preview_from_db()

    def _hydrate_preview_from_db(self) -> None:
        def snapshot(conn: sqlite3.Connection) -> tuple[tuple[int, int], list[sqlite3.Row] | None]:
            stamp = (conn.execute("PRAGMA data_version").fetchone()[0], self._preview_revision)
            if stamp == self._preview_stamp:
                return stamp, None
            return stamp, conn.execute(
                "SELECT id, sessions.path AS source, NULL AS cwd, refs.path AS ref "
                "FROM session_preview_refs AS refs JOIN sessions ON id = refs.session_id "
                "UNION ALL SELECT id, path, cwd, NULL FROM session_preview_cwds JOIN sessions ON id = session_id"
            ).fetchall()

        with self._preview_lock:
            stamp, rows = self._store.read(snapshot)
            if rows is None:
                return
            paths: dict[str, set[str]] = {}
            cwds: dict[str, str] = {}
            for row in rows:
                sid, source, cwd, ref = row
                if self._locator is not None and self._locator._is_excluded_dir(Path(source).parent.name):
                    continue
                if cwd is not None:
                    cwds[sid] = cwd
                else:
                    paths.setdefault(sid, set()).add(ref)
            if self._locator is not None:
                for sid, cwd in tuple(cwds.items()):
                    if self._locator.is_excluded_cwd(cwd):
                        cwds.pop(sid)
                        paths.pop(sid, None)
            for sid in paths.keys() | self._preview_paths.keys():
                refs = paths.get(sid, set())
                if refs != self._preview_paths.get(sid):
                    self._preview.update_session(sid, refs)
            self._preview_paths, self._preview_cwds, self._preview_stamp = paths, cwds, stamp

    @property
    def locator(self) -> SessionLocator | None:
        """Return the session locator, or None for explicitly registered sources only."""
        return self._locator

    def refresh(self, session_id: str, *, path: Path | str | None = None, max_seconds: float = 0) -> bool:
        """Catch up one transcript; return False if absent or still behind when the budget expires.

        A nonpositive budget does not impose a time limit. Completed windows stay committed.
        """
        deadline = time.monotonic() + max_seconds if max_seconds > 0 else float("inf")
        target = Path(path) if path is not None else (
            self._locator.find_session_file(session_id) if self._locator is not None else None
        )
        if target is None:
            return False
        return self._catchup_file(session_id, target, max_rounds=_REFRESH_ROUNDS, deadline=deadline)

    @staticmethod
    def _catchup_steps(
        index: Callable[..., TailScanResult], session_id: str, path: Path | str, *,
        max_bytes: int,
    ) -> Iterator[TailScanResult]:
        """Commit one window of ``index`` per step until the file end, or until only an unfinished line is left."""
        previous = -1
        while True:
            result = index(session_id, path, max_bytes=max_bytes, max_records=_REFRESH_RECORDS)
            yield result
            if result.next_offset >= result.incarnation[2] or result.next_offset == previous:
                return
            previous = result.next_offset

    def _catchup_file(
        self, session_id: str, path: Path | str, *, max_rounds: int, deadline: float = float("inf"),
    ) -> bool:
        bounded = deadline < float("inf")
        window_bytes = min(_REFRESH_BYTES, 1024 * 1024) if bounded else _REFRESH_BYTES

        def index(sid: str, fp: Path | str, *, max_bytes: int, max_records: int) -> TailScanResult:
            return self._index_session(sid, fp, max_bytes=max_bytes, max_records=max_records, deadline=deadline)

        steps = self._catchup_steps(index if bounded else self.index_session, session_id, path, max_bytes=window_bytes)
        try:
            for _ in range(max_rounds):
                if time.monotonic() >= deadline or (result := next(steps, None)) is None:
                    break
                if result.next_offset >= result.incarnation[2]:
                    return True
        except _IndexBudgetExpired:
            return False
        return False

    def _refresh_recent(
        self, files: list[tuple[float, str, Path, int]], deadline: float, *,
        priority: Callable[[tuple[float, str, Path, int]], tuple[bool, float]] | None = None,
    ) -> tuple[int, int, bool]:
        """Skip current cursors and spend one shared deadline on the remaining files, in input order."""
        cursors = self._store.read(lambda conn: {row["id"]: row for row in conn.execute(
            "SELECT id, path, dev, ino, size, mtime, ctime, offset FROM sessions "
            "WHERE id IN (SELECT value FROM json_each(?))", (json.dumps([sid for _, sid, _, _ in files]),),
        )})
        indexed = failed = 0
        behind = []
        for item in files:
            if time.monotonic() >= deadline:
                return indexed, failed, False
            _, sid, path, _ = item
            try:
                if _cursor_current(cursors.get(sid), path, path.stat(follow_symlinks=False)):
                    indexed += 1
                else:
                    behind.append(item)
            except OSError:
                failed += 1
        if priority is not None:
            behind.sort(key=priority)
        complete = not failed
        for _, sid, path, _ in behind:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return indexed, failed, False
                caught_up = self.refresh(sid, path=path, max_seconds=remaining)
                indexed += caught_up
                complete &= caught_up
            except (OSError, ValueError):
                failed += 1
                complete = False
        return indexed, failed, complete and time.monotonic() < deadline

    def warm_index(self, *, limit: int = _PREVIEW_MAX_SESSIONS, max_seconds: float = 5.0) -> dict[str, int]:
        """Warm recent sessions within a shared time budget; count current and failed files.

        Defaults to the preview candidate limit. A nonpositive budget removes the time limit.
        """
        if self._locator is None:
            return {"indexed": 0, "failed": 0}
        deadline = time.monotonic() + max_seconds if max_seconds > 0 else float("inf")
        indexed, failed, _ = self._refresh_recent(self._locator.iter_session_files(limit), deadline)
        return {"indexed": indexed, "failed": failed}

    def _in_search_scope(self, path: Path | str) -> bool:
        """Keep scratch (``/private/...``) and explainer projects out of cross-session indexing and search."""
        project = Path(path).parent.name
        excluded = self._locator._is_excluded_dir(project) if self._locator is not None else _LEGACY_EXPLAIN_CWD in project
        return not (project.startswith("-private") or excluded)

    def _index_queued(
        self, session_id: str, path: Path | str, *, max_bytes: int, max_records: int,
    ) -> TailScanResult:
        """Index one window of queued prompts under their own cursor; turns and their cursor stay untouched."""
        source = str(Path(path).absolute())

        def cursor(conn: sqlite3.Connection) -> sqlite3.Row | None:
            return conn.execute("SELECT * FROM queued_scans WHERE id = ?", (session_id,)).fetchone()

        known = self._store.read(cursor)
        result = _scan_window(source, known, max_bytes=max_bytes, max_records=max_records, needle=_QUEUED_NEEDLE)
        prompts = [
            (session_id, turn_id, prompt.text, start, length)
            for record, (start, length, _digest) in zip(result.records, result._spans, strict=True)
            if (turn_id := _record_id(record)) is not None
            and (prompt := _queued_prompt(record, session_id, turn_id)) is not None
        ]

        def commit(conn: sqlite3.Connection) -> None:
            if cursor(conn) != known:
                return  # Another process moved the cursor; the next step continues from there.
            if result.reset:
                conn.execute("DELETE FROM queued_prompts WHERE session_id = ?", (session_id,))
            conn.executemany("INSERT OR IGNORE INTO queued_prompts VALUES (?, ?, ?, ?, ?)", prompts)
            conn.execute(
                "INSERT OR REPLACE INTO queued_scans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, source, *result.incarnation, result.next_offset, result.boundary_digest,
                 result.boundary_length, *result._times),
            )

        self._store.transaction(commit)
        return result

    def sync_replaced_session(self, path: Path, before: os.stat_result, after: os.stat_result) -> int:
        """Move existing cursors to a replacement whose logical bytes the caller has verified identical.

        Compare the entire old file identity before rebinding either cursor. Return the number moved.
        """
        old, new = _file_snapshot(before), _file_snapshot(after)
        if old[2:4] != new[2:4] or not stat.S_ISREG(after.st_mode):
            raise ValueError("Replacement must preserve transcript size and modification time")

        def sync(conn: sqlite3.Connection) -> int:
            try:
                current = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                return 0
            if _file_snapshot(current) != new:
                return 0
            return sum(conn.execute(
                f"UPDATE {table} SET dev = ?, ino = ?, ctime = ? "
                "WHERE id = ? AND path = ? AND dev = ? AND ino = ? AND size = ? AND mtime = ? AND ctime = ?",
                (*new[:2], new[4], path.stem, str(path.absolute()), *old),
            ).rowcount for table in ("sessions", "queued_scans"))

        return self._store.transaction(sync)

    def backfill_index(self, *, max_bytes: float = float("inf"), max_seconds: float = 10.0) -> dict[str, int]:
        """Index session files that are new or have grown, newest first, until a budget is spent.

        A file is read twice, once for its turns and once, much faster, for its queued prompts. Every window is
        committed on its own with the file read outside the transaction, so a call may stop anywhere, the next
        one resumes mid-file, and other writers of the database only wait for one window. The budgets are
        checked between windows. Repeat while ``pending`` is not zero; ``bytes`` counts what this call read
        in both passes, and ``failed`` files are retried by the next call.
        """
        files: dict[str, Path] = {}
        for _mtime, sid, path, _size in self._locator.iter_session_files(sys.maxsize) if self._locator else ():
            if self._in_search_scope(path):
                files.setdefault(sid, path)

        def cursors(table: str) -> dict[str, sqlite3.Row]:
            return self._store.read(lambda conn: {row["id"]: row for row in conn.execute(
                f"SELECT id, path, dev, ino, size, mtime, ctime, offset FROM {table}",
            )})

        # The turns pass comes first: it registers the session that queued prompts refer to.
        passes = ((self.index_session, cursors("sessions")), (self._index_queued, cursors("queued_scans")))
        behind = []
        failed = 0
        for sid, path in files.items():
            try:
                info = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                failed += 1
                continue
            todo = []
            for index, known in passes:
                row = known.get(sid)
                if not _cursor_current(row, path, info):
                    todo.append((index, row["offset"] if row is not None else 0))
            if todo:
                behind.append((sid, path, todo))
        deadline = time.monotonic() + max_seconds
        indexed = scan_failed = spent = 0

        def exhausted() -> bool:
            return spent >= max_bytes or time.monotonic() >= deadline

        def finish(index: Callable[..., TailScanResult], sid: str, path: Path, offset: int) -> bool:
            nonlocal spent
            if exhausted():
                return False
            for step in self._catchup_steps(index, sid, path, max_bytes=_REFRESH_BYTES):
                spent += step.next_offset - (0 if step.reset else offset)
                offset = step.next_offset
                if offset < step.incarnation[2] and exhausted():
                    return False
            return True  # Or only an unfinished last line is left; a later append completes it.

        for sid, path, todo in behind:
            try:
                indexed += all(finish(index, sid, path, offset) for index, offset in todo)
            except (OSError, ValueError):
                scan_failed += 1
        return {"indexed": indexed, "failed": failed + scan_failed, "bytes": spent,
                "pending": len(behind) - indexed - scan_failed}

    def list_sessions(self, limit: int = 60) -> list[dict[str, Any]]:
        """List recent sessions (legacy context-picker shape); without a locator, the registered sources."""
        if self._locator is not None:
            return self._locator.list_sessions(limit)
        rows = self._store.read(lambda conn: conn.execute(
            "SELECT id, path FROM sessions ORDER BY id LIMIT ?", (max(1, min(limit, 200)),),
        ).fetchall())
        return [
            {"sid": str(row["id"]), "title": Path(str(row["path"])).stem or str(row["id"])[:8],
             "project_cwd": "", "path": str(row["path"]), "live": False}
            for row in rows
        ]

    def resolve_live_session(self, sid: str) -> dict[str, Any] | None:
        """Return the live roster registration for a session, or None."""
        return None if self._locator is None else self._locator.resolve_live_session(sid)

    def index_session(
        self, session_id: str, path: Path | str, *, max_bytes: int = 65536, max_records: int = 200,
    ) -> TailScanResult:
        return self._index_session(session_id, path, max_bytes=max_bytes, max_records=max_records)

    def _index_session(
        self, session_id: str, path: Path | str, *, max_bytes: int, max_records: int, deadline: float = float("inf"),
    ) -> TailScanResult:
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("Session ID is required")
        source = str(Path(path).absolute())

        for _attempt in range(3):
            if time.monotonic() >= deadline:
                raise _IndexBudgetExpired
            # 1. Read prior cursor state without holding a write transaction.
            known_before = self._store.read(
                lambda conn: conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            )
            # 2. Perform all JSONL disk I/O, decoding, and ref/cwd extraction OUTSIDE BEGIN IMMEDIATE.
            result = _scan_window(source, known_before, max_bytes=max_bytes, max_records=max_records, deadline=deadline)
            new_paths = _extract_referenced_paths(result.records)
            found_cwd = next(
                (r["cwd"].strip() for r in result.records if isinstance(r.get("cwd"), str) and r["cwd"].strip()),
                "",
            )
            projected = [
                (turn_id, _project(record, session_id, turn_id), start, length, digest)
                for record, (start, length, digest) in zip(result.records, result._spans, strict=True)
                if (turn_id := _record_id(record)) is not None
            ]

            # 3. Compare-and-commit inside BEGIN IMMEDIATE; retry if another writer advanced this session.
            def commit(conn: sqlite3.Connection) -> TailScanResult | None:
                cur = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                if cur != known_before:
                    return None
                if cur is not None and result.reset:
                    conn.execute("DELETE FROM turns WHERE session_id = ?", (session_id,))
                    conn.execute("DELETE FROM seen_turns WHERE session_id = ?", (session_id,))
                    conn.execute("DELETE FROM session_preview_refs WHERE session_id = ?", (session_id,))
                    conn.execute("DELETE FROM session_preview_cwds WHERE session_id = ?", (session_id,))
                lossless = not result.truncated and (cur is None or result.reset or cur["lossless"])
                conn.execute(
                    "INSERT INTO sessions (id, path, dev, ino, size, offset, boundary_digest, boundary_length, "
                    "mtime, ctime, lossless) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                    "path=excluded.path, dev=excluded.dev, ino=excluded.ino, size=excluded.size, offset=excluded.offset, "
                    "boundary_digest=excluded.boundary_digest, boundary_length=excluded.boundary_length, "
                    "mtime=excluded.mtime, ctime=excluded.ctime, lossless=excluded.lossless",
                    (session_id, source, *result.incarnation, result.next_offset, result.boundary_digest,
                     result.boundary_length, *result._times, lossless),
                )
                for turn_id, turn, start, length, digest in projected:
                    conn.execute(
                        "INSERT INTO seen_turns (session_id, turn_id) VALUES (?, ?) "
                        "ON CONFLICT(session_id, turn_id) DO UPDATE SET ambiguous=1",
                        (session_id, turn_id),
                    )
                    if turn is not None:
                        conn.execute(
                            "INSERT INTO turns(session_id, turn_id, role, text, start, length, record_digest) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(session_id, turn_id) DO NOTHING",
                            (session_id, turn_id, turn.role, turn.text, start, length, digest),
                        )
                if new_paths:
                    conn.executemany(
                        "INSERT OR IGNORE INTO session_preview_refs(session_id, path) VALUES (?, ?)",
                        [(session_id, p) for p in sorted(new_paths)],
                    )
                if found_cwd:
                    conn.execute(
                        "INSERT OR IGNORE INTO session_preview_cwds(session_id, cwd) VALUES (?, ?)",
                        (session_id, found_cwd),
                    )
                # The serialized connection also orders this revision with preview snapshot reads.
                if result.reset or new_paths or found_cwd:
                    self._preview_revision += 1
                return result

            committed = self._store.transaction(commit)
            if committed is not None:
                return committed
        # Unlikely concurrent contention fallback: return the latest scan.
        return result

    def _preview_candidates(
        self, path: Path | str, *, max_seconds: float = 3.0,
    ) -> tuple[tuple[str, ...], dict[str, int], dict[str, str], list[tuple[float, str, Path, int]],
               dict[str, dict[str, Any]], bool]:
        """Refresh recent transcripts within the budget and return known matches, roster and completeness."""
        deadline = time.monotonic() + max_seconds if max_seconds > 0 else float("inf")
        self._hydrate_preview_from_db()
        target = Path(os.path.realpath(path))
        directory = target if target.is_dir() else target.parent
        ancestors = (directory, *directory.parents)
        depths = {str(parent): depth for depth, parent in enumerate(ancestors)}
        projects = {encode_project_dir(parent): depth for depth, parent in reversed(tuple(enumerate(ancestors)))}
        with self._preview_lock:
            known_cwds = dict(self._preview_cwds)
        observed: list[tuple[float, str, Path, int]] = []
        live: dict[str, dict[str, Any]] = {}
        complete = True
        if self._locator is not None:
            observed = self._locator.iter_session_files(_PREVIEW_MAX_SESSIONS)
            live = self._locator.live_sessions_map()

            def priority(item: tuple[float, str, Path, int]) -> tuple[bool, float]:
                _, sid, fp, _ = item
                cwd = known_cwds.get(sid) or live.get(sid, {}).get("cwd")
                if not cwd and time.monotonic() < deadline and fp.parent.name not in projects:
                    cwd = head_cwd(fp, max_bytes=32 * 1024)
                depth = depths.get(os.path.realpath(cwd)) if cwd else projects.get(fp.parent.name)
                return sid not in live, float("inf") if depth is None else depth

            _, _, complete = self._refresh_recent(observed, deadline, priority=priority)
            self._hydrate_preview_from_db()
        with self._preview_lock:
            direct_sids = self._preview.match(path)
            cwds = dict(self._preview_cwds)
        cwd_depth = {sid: depths[actual] for sid, cwd in cwds.items() if (actual := os.path.realpath(cwd)) in depths}
        return direct_sids, cwd_depth, cwds, observed, live, complete and time.monotonic() < deadline

    def match(self, path: Path | str) -> tuple[str, ...]:
        """Return session IDs that touched ``path`` (file evidence via PreviewMatcher, then cwd match)."""
        direct_sids, cwd_depth, *_ = self._preview_candidates(path)
        return direct_sids or tuple(sorted(cwd_depth, key=lambda sid: (cwd_depth[sid], sid)))

    def match_preview_sessions(
        self, path: Path | str, *, workspace_root: Path | str | None = None, max_seconds: float = 3.0,
    ) -> dict[str, Any]:
        """Rank preview matches; return partial candidates when the refresh budget expires (nonpositive means unlimited)."""
        deadline = time.monotonic() + max_seconds if max_seconds > 0 else float("inf")
        direct_sids, cwd_depth, cwds, observed, live_map, complete = self._preview_candidates(path, max_seconds=max_seconds)
        direct = set(direct_sids)
        root_real = Path(os.path.realpath(workspace_root)) if workspace_root is not None else None
        mtime_by_sid = {sid: mt for mt, sid, _fp, _sz in observed}
        path_by_sid = {sid: fp for _mt, sid, fp, _sz in observed}
        ranked = sorted(
            (-int(sid in direct), cwd_depth.get(sid, 999), -mtime_by_sid.get(sid, 0.0), sid)
            for sid in direct | cwd_depth.keys()
        )
        candidates: list[dict[str, Any]] = []
        top = []
        for rank in ranked:
            direct_rank, depth, negative_mtime, sid = rank
            raw_cwd = cwds.get(sid, "")
            fp = path_by_sid.get(sid)
            if self._locator is not None and self._locator.is_excluded_cwd(raw_cwd):
                continue
            rel_cwd = os.path.relpath(os.path.realpath(raw_cwd), root_real) if root_real and raw_cwd else raw_cwd
            live_row = live_map.get(sid)
            title = ""
            if fp is not None and time.monotonic() < deadline:
                custom, automatic = tail_titles(fp, max_bytes=256 * 1024)
                job = self._locator.job_name(sid) if self._locator is not None else None
                title = custom or job or automatic
            candidates.append({
                "sid": sid,
                "title": title or (os.path.basename(raw_cwd) if raw_cwd else sid[:8]),
                "cwd": rel_cwd,
                "reason": "file_evidence" if direct_rank else ("same_directory" if depth == 0 else "parent_directory"),
                "last_activity": -negative_mtime,
                "online": bool(live_row),
                "can_inquire": bool(live_row and live_row.get("messagingSocketPath")),
            })
            top.append(rank)
            if len(top) == 5:
                break
        complete &= time.monotonic() < deadline
        recommended = ""
        if complete and candidates and candidates[0]["reason"] != "parent_directory":
            if len(top) == 1 or top[0][:-1] != top[1][:-1]:
                recommended = candidates[0]["sid"]
        return {"candidates": candidates, "complete": complete, "recommended_sid": recommended}

    def tail_session(
        self, session_id: str, *, max_bytes: int = 65536, max_records: int = 200,
        resume: TailScanResult | None = None,
    ) -> TailScanResult | None:
        row = self._store.read(lambda conn: conn.execute("SELECT path FROM sessions WHERE id = ?", (session_id,)).fetchone())
        if row is None:
            return None
        try:
            return scan_tail_jsonl(row["path"], max_bytes=max_bytes, max_records=max_records, resume=resume)
        except OSError as exc:
            if exc.errno in _UNAVAILABLE_SOURCE:
                return None
            raise

    def recent_assistant_texts(
        self,
        session_id: str,
        *,
        path: Path | str | None = None,
        limit: int = 200,
        max_chars: int = 600_000,
        max_catchup_bytes: int = 16 * 1024 * 1024,
    ) -> list[str] | None:
        """Return recent assistant text turns (oldest first) from the incremental SQLite index.

        Catches up bounded trailing appends inline; returns None when the source is unavailable or
        the index cannot reach its end within the catch-up budget, so callers can fall back.
        """
        if not isinstance(session_id, str) or not session_id.strip() or limit < 1 or max_chars < 1:
            return None
        target = Path(path) if path is not None else (
            self._locator.find_session_file(session_id) if self._locator is not None else None
        )
        if target is None:
            return None
        probe = stat_passive(target)
        if probe.status != "ok" or probe.is_dir or probe.size is None:
            return None
        source = str(target.absolute())
        known = self._store.read(
            lambda conn: conn.execute(
                "SELECT path, ino, size, offset FROM sessions WHERE id = ?", (session_id,),
            ).fetchone(),
        )
        same_file = (
            known is not None
            and known["path"] == source
            and known["ino"] == probe.ino
            and known["size"] <= probe.size
        )
        gap = (probe.size - int(known["offset"])) if same_file else probe.size
        if gap > max_catchup_bytes:
            return None
        caught_up = same_file and gap == 0
        if not caught_up:
            rounds = max(2, (max(0, max_catchup_bytes) // _REFRESH_BYTES) + 2)
            try:
                caught_up = self._catchup_file(session_id, target, max_rounds=rounds)
            except (OSError, ValueError):
                return None
        if not caught_up:
            return None
        cap = min(limit, 2000)
        rows = self._store.read(
            lambda conn: conn.execute(
                "SELECT text FROM turns WHERE session_id = ? AND role = 'assistant' AND text != '' "
                "ORDER BY start DESC, rowid DESC LIMIT ?",
                (session_id, cap),
            ).fetchall(),
        )
        total, keep = 0, []
        for row in rows:
            text = str(row["text"])
            total += len(text)
            if total > max_chars:
                break
            keep.append(text)
        return keep[::-1]

    def get_turns(
        self, session_id: str, *, offset: int = 0, limit: int = 50, turn_id: str | None = None,
    ) -> tuple[TranscriptTurn, ...]:
        cap = _page_limit(offset, limit)
        self.refresh(session_id)
        if turn_id is None:
            return self._select(
                session_id, "WHERE session_id = ? ORDER BY start, turns.rowid LIMIT ? OFFSET ?",
                (session_id, cap, offset),
            )
        return self._select(
            session_id, "WHERE session_id = ? AND turn_id = ? LIMIT ? OFFSET ?",
            (session_id, turn_id, cap, offset), attest=True,
        )

    def search_turns(
        self, session_id: str, query: str, *, offset: int = 0, limit: int = 50,
    ) -> tuple[TranscriptTurn, ...]:
        cap = _page_limit(offset, limit)
        literal = _fts_literal(query)
        if literal is None:
            return ()
        self.refresh(session_id)
        return self._select(
            session_id,
            "JOIN turn_search ON turn_search.rowid = turns.rowid "
            "WHERE session_id = ? AND turn_search MATCH ? ORDER BY rank, start, turns.rowid LIMIT ? OFFSET ?",
            (session_id, literal, cap, offset),
        )

    def search_messages(
        self, query: str, *, limit: int = 20, project: str | None = None, since: str | date | None = None,
        own_only: bool = True,
    ) -> tuple[TranscriptHit, ...]:
        """Find indexed messages of all sessions that contain every whitespace-separated term, newest first.

        Terms match as literal substrings, ignoring ASCII case, so short CJK words are found. By default only
        the user's own words are returned (see ``is_own_words`` and ``_queued_prompt``); ``own_only=False`` adds
        assistant turns and machine-written user rows, told apart by ``role`` and ``own``. ``project`` is a
        directory name under the projects root; ``since`` is a date, a datetime or an ISO 8601 string, in local
        time without an offset.

        Time and authorship are read from the transcript row at its indexed offset, so a session whose file is
        gone gives no hits. Nothing is indexed here: call ``backfill_index`` first to cover new messages.
        A message that a forked session copied is returned once, and so is a queued prompt that was sent again.
        """
        cap = _page_limit(0, limit)
        floor = float("-inf")
        if since is not None:
            parsed = _instant(since if isinstance(since, str) else since.isoformat())
            if parsed is None:
                raise ValueError("Invalid since date")
            floor = parsed
        if _fts_literal(query) is None:
            return ()
        terms = list(dict.fromkeys(query.split()))
        pattern = re.compile("|".join(map(re.escape, terms)), re.IGNORECASE | re.ASCII)
        likes = ["%" + re.sub(r"([\\%_])", r"\\\1", term) + "%" for term in terms]
        in_scope = "WHERE session_id IN (SELECT value FROM json_each(?1))"
        matches = "".join(f" AND text LIKE ?{number} ESCAPE '\\'" for number, _like in enumerate(likes, 2))

        def candidates(conn: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
            paths = {
                row["id"]: row["path"] for row in conn.execute("SELECT id, path FROM sessions ORDER BY id")
                if self._in_search_scope(row["path"]) and project in (None, Path(row["path"]).parent.name)
            }
            by_path: dict[str, list[sqlite3.Row]] = {}
            for row in conn.execute(
                f"SELECT session_id, turn_id, start, length FROM turns {in_scope}"
                + (" AND role = 'user'" if own_only else "") + matches
                + f" UNION ALL SELECT session_id, turn_id, start, length FROM queued_prompts {in_scope}{matches}"
                " ORDER BY session_id, start DESC",
                (json.dumps(list(paths)), *likes),
            ):
                by_path.setdefault(paths[row["session_id"]], []).append(row)
            return by_path

        streams = [
            self._stream_hits(path, rows, pattern, own_only=own_only, floor=floor)
            for path, rows in self._store.read(candidates).items()
        ]
        found: dict[tuple[str, str], tuple[float, int, TranscriptHit]] = {}
        newest: list[float] = []
        for item in heapq.merge(*streams, key=lambda item: item[0], reverse=True):
            if len(newest) == cap and item[0] < newest[0] - _MAX_DISORDER_S:
                break
            if found.setdefault((item[2].timestamp, item[2].turn_id), item) is item:
                heapq.heappush(newest, item[0])
                if len(newest) > cap:
                    heapq.heappop(newest)
        top = sorted(found.values(), key=lambda item: item[0], reverse=True)[:cap]
        return self._store.read(lambda conn: tuple(
            replace(hit, position=conn.execute(
                "SELECT count(*) FROM turns WHERE session_id = ? AND start < ?", (hit.session_id, start),
            ).fetchone()[0])
            for _when, start, hit in top
        ))

    @staticmethod
    def _stream_hits(
        path: str, rows: list[sqlite3.Row], pattern: re.Pattern[str], *, own_only: bool, floor: float,
    ) -> Iterator[tuple[float, int, TranscriptHit]]:
        """Read one session's candidate rows on demand, last written first, and yield ``(time, start, hit)``."""
        sent: dict[str, float] = {}
        for row in rows:
            record = _read_record(path, row["start"], row["length"])
            if record is None or _record_id(record) != row["turn_id"]:
                continue
            when = _instant(record.get("timestamp"))
            if when is None:
                continue
            if when < floor - _MAX_DISORDER_S:
                return
            prompt = _queued_prompt(record, row["session_id"], row["turn_id"])
            own = prompt is not None or is_own_words(record)
            turn = prompt or _project(record, row["session_id"], row["turn_id"])
            match = pattern.search(turn.text) if turn is not None else None
            if when < floor or (own_only and not own) or turn is None or match is None:
                continue
            if own and _sent_again(sent, turn.text, when, queued=prompt is not None):
                continue
            yield when, row["start"], TranscriptHit(
                turn.session_id, Path(path).parent.name, turn.turn_id, 0, record["timestamp"], turn.role, own,
                _snippet(turn.text, match), prompt is not None,
            )

    def _select(
        self, session_id: str, clause: str, params: tuple[Any, ...], *, attest: bool = False,
    ) -> tuple[TranscriptTurn, ...]:
        rows = self._store.read(lambda conn: conn.execute(
            "SELECT turns.*, sessions.path, sessions.dev, sessions.ino, sessions.size, "
            "sessions.offset, sessions.mtime, sessions.ctime, sessions.lossless, seen_turns.ambiguous "
            "FROM turns JOIN sessions ON sessions.id = turns.session_id "
            "JOIN seen_turns USING (session_id, turn_id)"
            + clause, params,
        ).fetchall())
        if not rows or (attest and rows[0]["ambiguous"]):
            return ()
        source = rows[0]
        turns = tuple(TranscriptTurn(session_id, row["turn_id"], row["role"], row["text"]) for row in rows)
        if not attest:
            try:
                info = os.stat(source["path"], follow_symlinks=False)
            except OSError as exc:
                if exc.errno in _UNAVAILABLE_SOURCE:
                    return ()
                raise
            return turns if _source_matches(source, info) else ()
        try:
            fd = _open_regular(source["path"])
        except ValueError:
            return ()
        except OSError as exc:
            if exc.errno in _UNAVAILABLE_SOURCE:
                return ()
            raise
        try:
            before = os.fstat(fd)
            if not _source_matches(source, before):
                return ()
            return (_attest(source, fd, before, turns[0]),)
        finally:
            os.close(fd)

    def read_asset(self, rel_path: str) -> bytes:
        with self._asset_lock:
            if self._asset_fd is None:
                raise ValueError("Transcript store is closed")
            fd = os.dup(self._asset_fd)
        try:
            return _read_scoped_asset(fd, rel_path)
        finally:
            os.close(fd)

    def close(self) -> None:
        self._store.close()
        with self._asset_lock:
            if self._asset_fd is not None:
                os.close(self._asset_fd)
                self._asset_fd = None
