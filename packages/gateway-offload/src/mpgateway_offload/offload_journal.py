"""Bounded, droppable offload decision audit appended as JSON lines.

Rows are already content-free decision metadata (counts, bases, enum verdict fields, never prompt
text). Each row is stamped and snapshotted on the producer side, then appended in FIFO order by the
single background writer of a ``BoundedTelemetrySink``. Overflow, write failures and invalid rows are
counted, never raised: an audit failure must not fail a request.
"""

from __future__ import annotations

from contextlib import suppress
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from mpcore.batch_queue import BoundedBatchQueue, SnapshotLimit, snapshot_payload

DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024


def _valid_utf8(chunk: bytes) -> bool:
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _tail_complete_lines(path: Path, existing_size: int, budget: int) -> bytes:
    """Read at most ``budget`` bytes of complete UTF-8 lines from the tail of ``path``."""
    if budget <= 0 or existing_size <= 0:
        return b""
    read_len = min(existing_size, budget)
    with path.open("rb") as inp:
        if read_len < existing_size:
            inp.seek(existing_size - read_len - 1)
            probe = inp.read(read_len + 1)
            if probe[:1] == b"\n":
                tail = probe[1:]
            else:
                nl = probe.find(b"\n")
                tail = probe[nl + 1:] if nl != -1 else b""
        else:
            tail = inp.read(read_len)
    if tail and not tail.endswith(b"\n"):
        last_nl = tail.rfind(b"\n")
        tail = tail[:last_nl + 1] if last_nl != -1 else b""
    if tail and not _valid_utf8(tail):
        tail = b"".join(line for line in tail.splitlines(keepends=True) if _valid_utf8(line))
    return tail


def _fit_payload_tail(payload: bytes, keep_bytes: int) -> bytes:
    """Keep the newest complete lines of ``payload`` fitting within ``keep_bytes`` (at least one line)."""
    lines = payload.splitlines(keepends=True)
    if not lines:
        return b""
    kept: list[bytes] = []
    total = 0
    for line in reversed(lines):
        if kept and total + len(line) > keep_bytes:
            break
        kept.append(line)
        total += len(line)
    kept.reverse()
    return b"".join(kept)


def _atomic_replace(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` in its own directory with mode 0600."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out:
            fd = -1
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if fd != -1:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            tmp_path.unlink()
        raise


class Journal:
    """Bounded decision journal at ``path`` (``None`` keeps rows in memory only, for views and tests)."""

    def __init__(
        self,
        path: Path | str | None,
        *,
        capacity: int = 1024,
        max_row_bytes: int = 64 * 1024,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        keep_bytes: int | None = None,
    ) -> None:
        resolved_keep = max(1, max_file_bytes // 2) if keep_bytes is None else keep_bytes
        if min(capacity, max_row_bytes, max_file_bytes, resolved_keep) <= 0 or resolved_keep > max_file_bytes:
            raise ValueError("invalid_journal_limits")
        self.path = Path(path) if path is not None else None
        self._capacity = capacity
        self._max_row_bytes = max_row_bytes
        self._max_file_bytes = max_file_bytes
        self._keep_bytes = resolved_keep
        self._sink: BoundedBatchQueue[dict[str, Any]] = BoundedBatchQueue(
            max_items=capacity, max_bytes=capacity * max_row_bytes,
            batch_callback=self._write if self.path is not None else None,
            batch_size=32, retain_delivered=self.path is None, dedupe=False)

    def append(self, row: dict[str, Any]) -> bool:
        """Stamp ``at`` (UTC, seconds), snapshot and enqueue; ``False`` when the row was dropped."""
        try:
            at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            stamped, charge = snapshot_payload({**row, "at": at}, self._max_row_bytes)
            if not isinstance(stamped, dict):
                raise SnapshotLimit("record_not_object")
        except (SnapshotLimit, TypeError, ValueError) as exc:
            self._sink.note("invalid", error=type(exc).__name__)
            self._sink.note("dropped")
            return False
        return self._sink.enqueue(stamped, size=charge)

    def _write(self, batch: list[dict[str, Any]]) -> None:
        assert self.path is not None
        payload = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in batch).encode("utf-8")
        try:
            existing_size = self.path.stat().st_size
        except FileNotFoundError:
            existing_size = 0
        if existing_size + len(payload) <= self._max_file_bytes:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(payload)
            return
        if len(payload) > self._max_file_bytes:
            combined = _fit_payload_tail(payload, self._keep_bytes)
        else:
            tail = _tail_complete_lines(self.path, existing_size, self._keep_bytes - len(payload))
            combined = tail + payload
        _atomic_replace(self.path, combined)
        self._sink.note("rotations")

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        """Newest retained rows first (memory-only journals retain everything up to capacity)."""
        return self._sink.recent(limit)

    def flush(self, timeout: float = 5.0) -> None:
        """Wait until every accepted row is written (raises ``TimeoutError``/``RuntimeError``)."""
        if self.path is not None:
            self._sink.flush(timeout)

    def persistence_status(self) -> dict[str, Any]:
        """``state, capacity, queued, in_flight, accepted, written, dropped, overflow, failures, invalid, closed, rotations, max_file_bytes, last_error``."""
        view = self._sink.queue_view()
        counts = view["counts"]
        return {"state": view["state"], "capacity": self._capacity, "queued": view["queued"],
                "in_flight": view["in_flight"], "accepted": counts.get("accepted", 0),
                "written": counts.get("written", 0), "dropped": counts.get("dropped", 0),
                "overflow": counts.get("overflow", 0), "failures": counts.get("retry_exhausted", 0),
                "invalid": counts.get("invalid", 0), "closed": counts.get("closed", 0),
                "rotations": counts.get("rotations", 0), "max_file_bytes": self._max_file_bytes,
                "last_error": view["last_error"], "path": self.path.name if self.path is not None else None}

    def close(self, timeout: float = 3.0) -> bool:
        """Stop accepting and drain for at most ``timeout`` seconds; ``False`` when rows were left."""
        return self._sink.close(timeout)
