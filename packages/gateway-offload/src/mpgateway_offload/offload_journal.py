"""Bounded, droppable offload decision audit appended as JSON lines.

Rows are already content-free decision metadata (counts, bases, enum verdict fields, never prompt
text). Each row is stamped and snapshotted on the producer side, then appended in FIFO order by the
single background writer of a ``BoundedTelemetrySink``. Overflow, write failures and invalid rows are
counted, never raised: an audit failure must not fail a request.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

from mpcore.batch_queue import BoundedBatchQueue, SnapshotLimit, snapshot_payload


class Journal:
    """Append-only decision journal at ``path`` (``None`` keeps rows in memory only, for views and tests)."""

    def __init__(self, path: Path | str | None, *, capacity: int = 1024, max_row_bytes: int = 64 * 1024) -> None:
        if min(capacity, max_row_bytes) <= 0:
            raise ValueError("invalid_journal_limits")
        self.path = Path(path) if path is not None else None
        self._capacity = capacity
        self._max_row_bytes = max_row_bytes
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
        text = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in batch)
        with self.path.open("a", encoding="utf-8") as out:
            out.write(text)

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        """Newest retained rows first (memory-only journals retain everything up to capacity)."""
        return self._sink.recent(limit)

    def flush(self, timeout: float = 5.0) -> None:
        """Wait until every accepted row is written (raises ``TimeoutError``/``RuntimeError``)."""
        if self.path is not None:
            self._sink.flush(timeout)

    def persistence_status(self) -> dict[str, Any]:
        """``state, capacity, queued, in_flight, accepted, written, dropped, overflow, failures, invalid, closed, last_error``."""
        view = self._sink.queue_view()
        counts = view["counts"]
        return {"state": view["state"], "capacity": self._capacity, "queued": view["queued"],
                "in_flight": view["in_flight"], "accepted": counts.get("accepted", 0),
                "written": counts.get("written", 0), "dropped": counts.get("dropped", 0),
                "overflow": counts.get("overflow", 0), "failures": counts.get("retry_exhausted", 0),
                "invalid": counts.get("invalid", 0), "closed": counts.get("closed", 0),
                "last_error": view["last_error"], "path": self.path.name if self.path is not None else None}

    def close(self, timeout: float = 3.0) -> bool:
        """Stop accepting and drain for at most ``timeout`` seconds; ``False`` when rows were left."""
        return self._sink.close(timeout)
