"""Derived transcript search and a read-only source port."""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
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
from .sessions import SessionLocator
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


@dataclass(frozen=True, slots=True)
class TranscriptTurn:
    session_id: str
    turn_id: str
    role: str
    text: str
    verified: bool = False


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


def _record_id(record: dict[str, Any]) -> str | None:
    turn_id = record.get("uuid", record.get("turn_id"))
    if not isinstance(turn_id, str) or not turn_id.strip():
        return None
    try:
        turn_id.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return turn_id


def _project(record: dict[str, Any], session_id: str, turn_id: str) -> TranscriptTurn | None:
    claimed_session = record.get("sessionId", record.get("session_id"))
    if claimed_session is not None and claimed_session != session_id:
        return None
    role = record.get("type", record.get("role"))
    if role not in ("user", "assistant"):
        return None
    if role == "assistant" and record.get("isSidechain"):
        return None
    message = record.get("message", {})
    if not isinstance(message, dict) or message.get("role", role) != role:
        return None
    content = message.get("content", record.get("text"))
    plain_text = isinstance(content, str)
    if isinstance(content, list):
        texts = [
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        plain_text = len(texts) == len(content)
        content = "\n".join(texts)
    if not isinstance(content, str) or not content.strip():
        return None
    verified = (
        claimed_session == session_id and role == "user" and plain_text
        and not any(record.get(flag) for flag in (
            "isMeta", "isSidechain", "isSynthetic", "toolUseResult", "isCompactSummary", "isVisibleInTranscriptOnly",
        ))
    )
    # SQLite strings require valid UTF-8, including JSON-escaped code points.
    try:
        content.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return TranscriptTurn(session_id, turn_id, role, content, verified)


def _page_limit(offset: int, limit: int) -> int:
    if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or limit < 1:
        raise ValueError("Invalid transcript pagination")
    return min(limit, _MAX_PAGE)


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


def _scan_oversized_line(
    source: str,
    start_offset: int,
    incarnation: tuple[int, int, int],
    *,
    max_bytes: int,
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
        try:
            self._store = SqliteStore(db_path, (
                Migration(1, "transcripts", _SCHEMA),
                Migration(2, "transcript_attestation", _ATTESTATION_SCHEMA),
                Migration(3, "transcript_preview", _PREVIEW_SCHEMA),
            ))
        except BaseException:
            os.close(self._asset_fd)
            raise
        self._hydrate_preview_from_db()

    def _hydrate_preview_from_db(self) -> None:
        ref_rows, cwd_rows = self._store.read(lambda conn: (
            conn.execute("SELECT session_id, path FROM session_preview_refs").fetchall(),
            conn.execute("SELECT session_id, cwd FROM session_preview_cwds").fetchall(),
        ))
        with self._preview_lock:
            for row in cwd_rows:
                self._preview_cwds[str(row["session_id"])] = str(row["cwd"])
            by_session: dict[str, set[str]] = {}
            for row in ref_rows:
                by_session.setdefault(str(row["session_id"]), set()).add(str(row["path"]))
            for sid, paths in by_session.items():
                self._preview_paths[sid] = paths
                self._preview.update_session(sid, paths)

    @property
    def locator(self) -> SessionLocator | None:
        """Return the session locator, or None for explicitly registered sources only."""
        return self._locator

    def refresh(self, session_id: str, *, path: Path | str | None = None) -> bool:
        """Locate (or reuse) a session transcript and index it to its current end; return False when not found."""
        target = Path(path) if path is not None else (
            self._locator.find_session_file(session_id) if self._locator is not None else None
        )
        if target is None:
            return False
        return self._catchup_file(session_id, target, max_rounds=_REFRESH_ROUNDS)

    def _catchup_file(self, session_id: str, path: Path | str, *, max_rounds: int) -> bool:
        previous = -1
        for _ in range(max_rounds):
            result = self.index_session(
                session_id, path, max_bytes=_REFRESH_BYTES, max_records=_REFRESH_RECORDS,
            )
            if result.next_offset >= result.incarnation[2]:
                return True
            if result.next_offset == previous:
                return False
            previous = result.next_offset
        return False

    def warm_index(self, *, limit: int = 40) -> dict[str, int]:
        """Catch up the index for the most recent sessions; return counts of indexed and failed files."""
        if self._locator is None:
            return {"indexed": 0, "failed": 0}
        indexed = failed = 0
        for _mtime, sid, path, _size in self._locator.iter_session_files(limit):
            try:
                if self.refresh(sid, path=path):
                    indexed += 1
            except (OSError, ValueError):
                failed += 1
        return {"indexed": indexed, "failed": failed}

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
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("Session ID is required")
        source = str(Path(path).absolute())

        def _cursor_from_row(known: sqlite3.Row | None) -> tuple[str | None, int | None, int | None, TailScanResult | None]:
            if known is None or known["path"] != source:
                return None, None, None, None
            return (
                known["path"], known["offset"], known["ino"],
                TailScanResult(
                    (known["dev"], known["ino"], known["size"]), (), known["offset"], False, 0,
                    boundary_digest=known["boundary_digest"], boundary_length=known["boundary_length"],
                    _times=(known["mtime"], known["ctime"]),
                ),
            )

        for _attempt in range(3):
            # 1. Read prior cursor state without holding a write transaction.
            known_before = self._store.read(
                lambda conn: conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            )
            exp_path, exp_offset, exp_ino, resume = _cursor_from_row(known_before)
            # 2. Perform all JSONL disk I/O, decoding, and ref/cwd extraction OUTSIDE BEGIN IMMEDIATE.
            result = _scan_jsonl(source, max_bytes=max_bytes, max_records=max_records, resume=resume, from_end=False)
            did_reset = known_before is not None and (resume is None or result.reset)
            if did_reset:
                result = replace(result, reset=True)
            if result.truncated and not result.records:
                line_start = 0 if (resume is None or result.reset) else resume.next_offset
                rec, span, next_off, b_digest, b_len, lossless_line = _scan_oversized_line(
                    source, line_start, result.incarnation, max_bytes=max_bytes,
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
                cur_key = (None, None, None) if cur is None else (cur["path"], cur["offset"], cur["ino"])
                exp_key = (None, None, None) if known_before is None else (
                    known_before["path"], known_before["offset"], known_before["ino"],
                )
                if cur_key != exp_key:
                    return None
                if cur is not None and did_reset:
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
                return result

            committed = self._store.transaction(commit)
            if committed is not None:
                self._apply_preview_update(session_id, new_paths, found_cwd, reset=committed.reset)
                return committed
        # Unlikely concurrent contention fallback: return the latest scan.
        return result

    def _apply_preview_update(
        self, session_id: str, new_paths: set[str], found_cwd: str, *, reset: bool = False,
    ) -> None:
        with self._preview_lock:
            if reset:
                self._preview_paths.pop(session_id, None)
                self._preview_cwds.pop(session_id, None)
            if found_cwd and session_id not in self._preview_cwds:
                self._preview_cwds[session_id] = found_cwd
            if new_paths or reset:
                bucket = self._preview_paths.setdefault(session_id, set())
                bucket.update(new_paths)
                self._preview.update_session(session_id, bucket)

    def _preview_candidates(
        self, path: Path | str,
    ) -> tuple[set[str], dict[str, int], dict[str, str], list[tuple[float, str, Path, int]]]:
        """Refresh bounded recent transcripts once (reusing observed paths) and rank direct + cwd matches."""
        observed: list[tuple[float, str, Path, int]] = []
        if self._locator is not None:
            observed = self._locator.iter_session_files(_PREVIEW_MAX_SESSIONS)
            for _mtime, sid, fp, _sz in observed:
                try:
                    self.refresh(sid, path=fp)
                except (OSError, ValueError):
                    continue
        direct_sids = set(self._preview.match(path))
        target_real = Path(os.path.realpath(path))
        target_dir = target_real.parent if not target_real.is_dir() else target_real
        with self._preview_lock:
            cwds = dict(self._preview_cwds)
        cwd_depth: dict[str, int] = {}
        for sid, raw_cwd in cwds.items():
            try:
                rel = target_dir.relative_to(Path(os.path.realpath(raw_cwd)))
            except (OSError, ValueError):
                continue
            cwd_depth[sid] = len(rel.parts)
        return direct_sids, cwd_depth, cwds, observed

    def match(self, path: Path | str) -> tuple[str, ...]:
        """Return session IDs that touched ``path`` (file evidence via PreviewMatcher, then cwd match)."""
        direct_sids, cwd_depth, _cwds, _observed = self._preview_candidates(path)
        if direct_sids:
            return self._preview.match(path)
        return tuple(sid for _depth, sid in sorted((depth, sid) for sid, depth in cwd_depth.items()))

    def match_preview_sessions(self, path: Path | str, *, workspace_root: Path | str | None = None) -> dict[str, Any]:
        """Match sessions for a previewed file with legacy candidate shape (direct evidence + cwd + live roster)."""
        direct_sids, cwd_depth, cwds, observed = self._preview_candidates(path)
        root_real = Path(os.path.realpath(workspace_root)) if workspace_root is not None else None
        live_map = self._locator.live_sessions_map() if self._locator is not None else {}
        mtime_by_sid = {sid: mt for mt, sid, _fp, _sz in observed}
        path_by_sid = {sid: fp for _mt, sid, fp, _sz in observed}
        ranked: list[tuple[tuple[int, int, float, str], dict[str, Any]]] = []
        for sid in direct_sids | set(cwd_depth):
            raw_cwd = cwds.get(sid) or ""
            fp = path_by_sid.get(sid)
            if not raw_cwd and fp is not None:
                from mptranscripts.sessions import head_cwd
                raw_cwd = head_cwd(fp)
            if self._locator is not None and raw_cwd and self._locator.is_excluded_cwd(raw_cwd):
                continue
            is_direct = sid in direct_sids
            depth = cwd_depth.get(sid, 999)
            reason = "file_evidence" if is_direct else ("same_directory" if depth == 0 else "parent_directory")
            rel_cwd = raw_cwd
            if root_real is not None and raw_cwd:
                try:
                    rel_cwd = os.path.relpath(os.path.realpath(raw_cwd), root_real)
                except ValueError:
                    rel_cwd = raw_cwd
            live_row = live_map.get(sid)
            mtime = float(mtime_by_sid.get(sid, 0.0))
            title = ""
            if fp is not None:
                from mptranscripts.sessions import tail_titles
                custom_title, ai_title = tail_titles(fp)
                job = self._locator.job_name(sid) if self._locator is not None else None
                title = custom_title or job or ai_title
            cand: dict[str, Any] = {
                "sid": sid,
                "title": title or (os.path.basename(raw_cwd) if raw_cwd else sid[:8]),
                "cwd": rel_cwd,
                "reason": reason,
                "last_activity": mtime,
                "online": bool(live_row),
                "can_inquire": bool(live_row and live_row.get("messagingSocketPath")),
            }
            ranked.append(((-int(is_direct), depth, -mtime, sid), cand))
        ranked.sort(key=lambda item: item[0])
        top = ranked[:5]
        candidates = [cand for _key, cand in top]
        recommended = ""
        if candidates and candidates[0]["reason"] != "parent_directory":
            if len(top) == 1 or top[0][0][:-1] != top[1][0][:-1]:
                recommended = candidates[0]["sid"]
        return {"candidates": candidates, "complete": True, "recommended_sid": recommended}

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
