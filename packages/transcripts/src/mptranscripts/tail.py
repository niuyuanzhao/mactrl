"""Incarnation-aware, bounded JSONL projection."""

from __future__ import annotations

import json
import mmap
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from mpcore.fs import sha256_hex

from mpcore.scoped_fs import file_snapshot as _file_snapshot, open_scoped_regular as _open_regular

from .rows import _decode_record

_Incarnation = tuple[int, int, int]
_CHUNK_BYTES = 8192
_BOUNDARY_BYTES = 256
_COMPACTED = b'"subtype":"compact_boundary"'
_KEPT_REACH = 64 * 1024 * 1024  # kept messages stand at most a few megabytes before their boundary record


@dataclass(frozen=True, slots=True)
class TailScanResult:
    incarnation: _Incarnation
    records: tuple[dict[str, Any], ...]
    next_offset: int
    truncated: bool
    omitted_bytes: int
    _spans: tuple[tuple[int, int, str], ...] = field(default=(), repr=False, compare=False)
    boundary_digest: str | None = None
    boundary_length: int = 0
    reset: bool = False
    _times: tuple[int | None, int | None] = field(default=(None, None), repr=False, compare=False)


def live_start(session: BinaryIO) -> int:
    """Return the offset of the part that Claude Code still loads, or 0 for a session that was never compacted.

    That part begins with the messages the last compaction kept, which stand before its boundary record. A session
    file cut there continues the conversation exactly as the whole file does. The position of the open file stays.
    """
    if not os.fstat(session.fileno()).st_size:
        return 0
    with mmap.mmap(session.fileno(), 0, access=mmap.ACCESS_READ) as data:
        found = len(data)
        while (found := data.rfind(_COMPACTED, 0, found)) >= 0:
            start = data.rfind(b"\n", 0, found) + 1
            record = _decode_record(data[start:end] if (end := data.find(b"\n", found)) >= 0 else b"")
            if record and record.get("subtype") == "compact_boundary" and not record.get("isSidechain"):
                return min((at for uuid in _kept_uuids(record) if (at := _line_of(data, uuid, start)) >= 0), default=start)
    return 0


def _kept_uuids(boundary: dict[str, Any]) -> set[str]:
    """Messages that a compaction kept, as its boundary record names them."""
    kept = boundary.get("compactMetadata") or {}
    segment = kept.get("preservedSegment") or {}
    named = {*((kept.get("preservedMessages") or {}).get("uuids") or ()), segment.get("headUuid"), segment.get("tailUuid")}
    return {uuid for uuid in named if isinstance(uuid, str)}


def _line_of(data: mmap.mmap, uuid: str, before: int) -> int:
    """Start of the last line before ``before`` that carries this uuid, or -1."""
    at = data.rfind(b'"uuid":' + json.dumps(uuid).encode(), max(0, before - _KEPT_REACH), before)
    return data.rfind(b"\n", 0, at) + 1 if at >= 0 else -1


def _read_window(fd: int, start: int, end: int) -> bytes:
    chunks = []
    for offset in range(start, end, _CHUNK_BYTES):
        count = min(_CHUNK_BYTES, end - offset)
        chunk = os.pread(fd, count, offset)
        chunks.append(chunk)
        if len(chunk) != count:
            break
    return b"".join(chunks)


def _read_records(
    raw: bytes, start: int, *, aligned: bool, latest: bool, limit: int, full_window: bool, needle: bytes = b"",
) -> tuple[tuple[dict[str, Any], ...], tuple[tuple[int, int, str], ...], int, int]:
    offset = 0
    if not aligned:
        boundary = raw.find(b"\n")
        offset = len(raw) if boundary == -1 else boundary + 1
    skipped = offset
    records = []
    spans = []
    while (boundary := raw.find(b"\n", offset)) >= 0:
        end = boundary + 1
        # Decoding dominates a scan, so a caller after rare rows names bytes that they must contain.
        record = _decode_record(raw[offset:boundary]) if raw.find(needle, offset, boundary) >= 0 else None
        if record is not None:
            records.append(record)
            spans.append((start + offset, end - offset, sha256_hex(raw[offset:end])))
        offset = end
        if not latest and len(records) == limit:
            break
    # A record filling the entire budget without a newline cannot be replayed
    # within this budget. Advance across it without parsing any of its fragments.
    if not offset and full_window and raw:
        offset = skipped = len(raw)
    if latest and len(records) > limit:
        skipped = spans[-limit][0] - start
    return tuple(records[-limit:]), tuple(spans[-limit:]), start + offset, skipped


def scan_tail_jsonl(
    path: Path | str, *, max_bytes: int = 65536, max_records: int = 200,
    resume: TailScanResult | None = None,
) -> TailScanResult:
    """Read the latest bounded window, or advance a valid resume cursor in order.

    Offsets count bytes. Only newline-terminated UTF-8 objects are emitted;
    incomplete records within budget are retried from their first byte. An
    oversized record is skipped. With a resume cursor, unread records after
    the byte or record cap remain pending rather than omitted. Boundary reads
    and retries share the byte cap; an invalid cursor sets reset.
    """
    return _scan_jsonl(path, max_bytes=max_bytes, max_records=max_records, resume=resume, from_end=True)


def _scan_jsonl(
    path: Path | str, *, max_bytes: int, max_records: int,
    resume: TailScanResult | None, from_end: bool, needle: bytes = b"",
) -> TailScanResult:
    if type(max_bytes) is not int or type(max_records) is not int or min(max_bytes, max_records) < 1:
        raise ValueError("Tail budgets must be positive integers")
    remaining = max_bytes
    fd = _open_regular(path)

    def read(start: int, end: int) -> bytes:
        nonlocal remaining
        if end - start > remaining:
            raise OSError("Transcript read budget cannot fit a consistent window")
        raw = _read_window(fd, start, end)
        # Each full chunk consumed its length; a short read was the last call.
        remaining -= min(end - start, ((len(raw) // _CHUNK_BYTES) + 1) * _CHUNK_BYTES)
        return raw

    try:
        for attempt in range(3):
            info = os.fstat(fd)
            before = _file_snapshot(info)
            dev, ino, size, mtime, ctime = before
            same_inode = resume is not None and resume.incarnation[:2] == (dev, ino)
            # A verified APFS copy keeps the logical size and mtime. Still require the
            # cursor witness: a compressed file is not necessarily the same transcript.
            compressed_copy = (
                resume is not None and not same_inode and resume.next_offset > 0
                and resume.incarnation[0] == dev and resume.incarnation[2] == size
                and resume._times[0] == mtime
                and getattr(info, "st_flags", 0) & getattr(stat, "UF_COMPRESSED", 0x20)
            )
            can_resume = (
                resume is not None and (same_inode or compressed_copy)
                and 0 <= resume.next_offset <= resume.incarnation[2] <= size
                and 0 <= resume.boundary_length <= min(_BOUNDARY_BYTES, resume.next_offset)
                and (resume.boundary_length > 0 or resume.next_offset == 0)
                and resume.boundary_digest is not None
            )
            checked_resume = can_resume
            boundary = b""
            window_budget = max_bytes
            base = 0
            if can_resume and resume is not None:
                base = resume.next_offset
                length = resume.boundary_length
                if length >= max_bytes and base < size:
                    raise OSError("Transcript read budget cannot fit its boundary witness and new data")
                boundary = read(base - length, base)
                window_budget -= length
                can_resume = (
                    len(boundary) == length and sha256_hex(boundary) == resume.boundary_digest
                    and (compressed_copy or resume.incarnation[2] < size or resume._times == (mtime, ctime))
                )
                if not can_resume:
                    base, boundary = 0, b""
            latest = from_end and not can_resume
            start = max(0, size - window_budget) if latest else base
            end = min(size, start + window_budget)
            raw = read(start, end)
            after = _file_snapshot(os.fstat(fd))
            if len(raw) == end - start and after == before:
                break
            # Under active appends (same inode, monotonic growth), retry once only when
            # remaining budget can fit the NEXT iteration's full read (including resume boundary
            # witness and the grown size) so truncate+regrow is caught without exhausting budget.
            grew_in_place = len(raw) == end - start and after[:2] == (dev, ino) and after[2] > size
            if grew_in_place:
                next_size = after[2]
                if checked_resume and resume is not None:
                    next_boundary_len = resume.boundary_length
                    next_window_budget = max_bytes - next_boundary_len
                    if can_resume:
                        next_needed = next_boundary_len + min(max(0, next_size - base), next_window_budget)
                    else:
                        next_start = max(0, next_size - next_window_budget) if from_end else 0
                        next_needed = next_boundary_len + (min(next_size, next_start + next_window_budget) - next_start)
                else:
                    next_start = max(0, next_size - max_bytes) if from_end else 0
                    next_needed = min(next_size, next_start + max_bytes) - next_start
            else:
                next_needed = 0
            if grew_in_place and (attempt >= 1 or next_needed > remaining):
                if base > 0 and boundary:
                    check_len = len(boundary)
                    if check_len <= remaining:
                        recheck = read(base - check_len, base)
                        if recheck == boundary:
                            break
                    else:
                        break
                elif raw:
                    tail_len = min(_BOUNDARY_BYTES, len(raw))
                    if tail_len <= remaining:
                        recheck = read(end - tail_len, end)
                        if recheck == raw[-tail_len:]:
                            break
                    else:
                        break
                else:
                    break
        else:
            raise OSError("Transcript changed while reading its tail")
    finally:
        os.close(fd)

    if latest and start:
        # Include the alignment byte in the physical cap, not as a separate read.
        boundary, raw = raw[:1], raw[1:]
        aligned = boundary == b"\n"
        start += 1
    else:
        aligned = not start or boundary.endswith(b"\n")
    records, spans, offset, skipped = _read_records(
        raw, start, aligned=aligned, latest=latest, limit=max_records,
        full_window=end < size or len(boundary) + len(raw) == max_bytes, needle=needle,
    )
    # Reuse bytes already read. Leave room for forward progress when resuming
    # with the same budget, even on very small windows.
    length = min(_BOUNDARY_BYTES, max(1, max_bytes // 8))
    consumed = offset - start
    anchor = boundary[-(length - consumed):] if consumed < length else b""
    anchor += raw[max(0, consumed - length):consumed]
    omitted = start - base + skipped
    return TailScanResult(
        (dev, ino, size), records, offset, bool(omitted), omitted, spans,
        boundary_digest=sha256_hex(anchor) if anchor or not offset else None,
        boundary_length=len(anchor), reset=resume is not None and not can_resume,
        _times=(mtime, ctime),
    )
