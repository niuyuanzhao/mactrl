"""Generic bounded batch delivery queue, safe JSON-like payload snapshotting, and disjoint-set grouping."""

from __future__ import annotations

import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import islice
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class SnapshotLimit(ValueError):
    """A record exceeded the byte charge, nesting depth, or contained an unsupported object."""


def snapshot_payload(value: Any, max_bytes: int) -> tuple[Any, int]:
    """Copy JSON-like containers without copying strings; return (copy, conservative byte charge).

    The charge counts every reference, including shared objects, and the
    transient amplification of later JSON encoding. Cycles, foreign objects,
    depth over 128 or a charge over ``max_bytes`` raise ``SnapshotLimit``.
    """
    charged = 0
    ancestors: set[int] = set()

    def clone(item: Any, depth: int = 0) -> Any:
        nonlocal charged
        charged += sys.getsizeof(item) * 8 + 64
        if charged > max_bytes or depth > 128:
            raise SnapshotLimit("record_limit")
        if item is None or isinstance(item, (str, bytes, bool, int, float)):
            return item
        if not isinstance(item, (dict, list, tuple)):
            raise SnapshotLimit("unsupported_record_type")
        identity = id(item)
        if identity in ancestors:
            raise SnapshotLimit("record_cycle")
        ancestors.add(identity)
        try:
            if isinstance(item, dict):
                return {clone(k, depth + 1): clone(v, depth + 1) for k, v in item.items()}
            items = [clone(v, depth + 1) for v in item]
            return tuple(items) if isinstance(item, tuple) else items
        finally:
            ancestors.remove(identity)

    return clone(value), charged


def disjoint_groups(count: int, edges: Iterable[tuple[int, int]]) -> dict[int, int]:
    """Index -> smallest-index representative after unioning every ``(a, b)`` pair."""
    parent = list(range(count))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for a, b in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    return {index: find(index) for index in range(count)}


def _default_size(item: Any) -> int:
    dump = getattr(item, "model_dump_json", None)
    if callable(dump):
        return len(dump().encode("utf-8"))
    return sys.getsizeof(item)


def _default_key(item: Any) -> str:
    return str(getattr(item, "event_id", id(item)))


@dataclass(slots=True)
class _Entry:
    seq: int
    item: Any
    size: int
    at: float


class BoundedBatchQueue(Generic[T]):
    """Single-consumer bounded batch queue: drop-newest overflow, ordered batches, bounded retries.

    Items are charged against item and byte caps until they settle. With
    ``retain_delivered`` the newest settled items stay readable through
    ``recent`` until newer offers need the capacity.
    """

    def __init__(
        self, max_items: int = 1024, max_bytes: int = 4 * 1024 * 1024, *,
        batch_callback: Callable[[list[T]], None] | None = None,
        batch_size: int = 32, flush_interval: float = 0.0, max_retries: int = 0,
        retry_delay: float = 0.25, retain_delivered: bool = True, dedupe: bool = True,
        size_of: Callable[[T], int] = _default_size, key_of: Callable[[T], str] = _default_key,
    ) -> None:
        if max_items <= 0 or max_bytes <= 0 or batch_size <= 0:
            raise ValueError("telemetry capacities must be positive")
        if flush_interval < 0 or retry_delay < 0 or max_retries < 0:
            raise ValueError("telemetry timing and retry limits must be nonnegative")
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._batch_size = min(batch_size, max_items)
        self._flush_interval = flush_interval
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._retain = retain_delivered
        self._dedupe = dedupe
        self._size_of = size_of
        self._key_of = key_of
        self._callback = batch_callback
        self._pool = ThreadPoolExecutor(max_workers=1) if batch_callback is not None else None
        self._changed = threading.Condition()
        self._recent: deque[_Entry] = deque()
        self._pending: deque[_Entry] = deque()
        self._ids: set[str] = set()
        self._bytes = self._dropped = self._accepted = self._settled = self._inflight = 0
        self._failed_batches = self._first_failure = 0
        self._high_items = self._high_bytes = 0
        self._counts: Counter[str] = Counter()
        self._last_error: str | None = None
        self._close_deadline: float | None = None
        self._running = False
        self._closed = False

    @property
    def dropped_count(self) -> int:
        with self._changed:
            return self._dropped

    def enqueue(self, event: T, *, size: int | None = None) -> bool:
        charge = self._size_of(event) if size is None else size
        key = self._key_of(event) if self._dedupe else None
        with self._changed:
            if self._closed:
                self._drop_locked("closed")
                return False
            if key is not None and key in self._ids:
                return False
            if charge > self._max_bytes:
                self._drop_locked("invalid_or_oversized")
                return False
            retained_bytes = self._bytes
            retire = 0
            for entry in self._recent:
                if len(self._recent) - retire < self._max_items and retained_bytes + charge <= self._max_bytes:
                    break
                if entry.seq > self._settled:
                    self._drop_locked("overflow")
                    return False
                retained_bytes -= entry.size
                retire += 1
            for _ in range(retire):
                self._forget(self._recent.popleft())
            self._bytes = retained_bytes + charge
            self._accepted += 1
            self._counts["accepted"] += 1
            entry = _Entry(self._accepted, event, charge, time.monotonic())
            self._recent.append(entry)
            if key is not None:
                self._ids.add(key)
            self._high_items = max(self._high_items, len(self._recent))
            self._high_bytes = max(self._high_bytes, self._bytes)
            if self._pool is not None:
                self._pending.append(entry)
                if not self._running:
                    self._running = True
                    self._pool.submit(self._deliver)
                self._changed.notify_all()
            return True

    def note(self, kind: str, *, error: str | None = None) -> None:
        """Count a producer-side outcome (for example an omitted payload) in the queue view."""
        with self._changed:
            self._counts[kind] += 1
            if error is not None:
                self._last_error = error

    def recent(self, limit: int = 100) -> list[T]:
        with self._changed:
            return [entry.item for entry in islice(reversed(self._recent), limit)]

    def stats(self) -> dict[str, Any]:
        with self._changed:
            return {
                "items": len(self._recent), "bytes": self._bytes,
                "pending": len(self._pending) + self._inflight,
                "accepted_count": self._accepted, "dropped_count": self._dropped,
                "failed_batches": self._failed_batches,
                "max_items": self._max_items, "max_bytes": self._max_bytes,
            }

    def queue_view(self) -> dict[str, Any]:
        """Content-free queue status view."""
        with self._changed:
            if self._pool is None and not self._closed:
                state = "memory"
            elif self._closed:
                state = "stopping" if self._running else "stopped"
            else:
                state = "running" if self._accepted else "new"
            return {
                "state": state, "queued": len(self._pending), "in_flight": self._inflight,
                "outstanding": len(self._pending) + self._inflight,
                "retained_bytes": self._bytes, "max_items": self._max_items,
                "max_bytes": self._max_bytes, "batch_size": self._batch_size,
                "high_items": self._high_items, "high_bytes": self._high_bytes,
                "last_error": self._last_error, "counts": dict(self._counts), "durable": False,
            }

    def flush(self, timeout: float = 5.0) -> None:
        """Wait for delivery of the accepted prefix, without waiting for newer offers."""
        with self._changed:
            target = self._accepted
            if self._pool is None:
                self._recent.clear()
                self._ids.clear()
                self._bytes = 0
                self._settled = target
                return
            if not self._changed.wait_for(lambda: self._settled >= target, timeout=timeout):
                raise TimeoutError("telemetry delivery did not drain")
            if 0 < self._first_failure <= target:
                raise RuntimeError("telemetry batch delivery failed; see failed_batches")

    def close(self, timeout: float = 5.0) -> bool:
        """Stop accepting, deliver pending items until the deadline, then drop the remainder."""
        drained = True
        pool: ThreadPoolExecutor | None = None
        with self._changed:
            self._closed = True
            self._close_deadline = time.monotonic() + max(0.0, timeout)
            self._changed.notify_all()
            target = self._accepted
            pool = self._pool
            if pool is not None:
                drained = self._changed.wait_for(
                    lambda: self._settled >= target and not self._running,
                    timeout=timeout,
                )
                self._pool = None
        if pool is not None:
            pool.shutdown(wait=drained)
        return drained

    def _drop_locked(self, reason: str) -> None:
        self._dropped += 1
        self._counts["dropped"] += 1
        self._counts[reason] += 1

    def _forget(self, entry: _Entry) -> None:
        if self._dedupe:
            self._ids.discard(self._key_of(entry.item))

    def _expired(self) -> bool:
        return self._close_deadline is not None and time.monotonic() >= self._close_deadline

    def _settle_locked(self, batch: list[_Entry], written: bool, reason: str | None = None) -> None:
        count = len(batch)
        if written:
            self._counts["written"] += count
            self._counts["batches"] += 1
        else:
            self._failed_batches += 1
            self._first_failure = self._first_failure or batch[0].seq
            self._dropped += count
            self._counts["dropped"] += count
            self._counts[reason or "retry_exhausted"] += count
        self._inflight = 0
        self._settled = batch[-1].seq
        if not self._retain:
            while self._recent and self._recent[0].seq <= self._settled:
                entry = self._recent.popleft()
                self._bytes -= entry.size
                self._forget(entry)
        self._changed.notify_all()

    def _deliver(self) -> None:
        callback = self._callback
        assert callback is not None
        while True:
            with self._changed:
                if self._pending and self._flush_interval > 0:
                    due = self._pending[0].at + self._flush_interval
                    while (not self._closed and len(self._pending) < self._batch_size
                           and (now := time.monotonic()) < due):
                        self._changed.wait(due - now)
                if self._pending and self._expired():
                    expired = list(self._pending)
                    self._pending.clear()
                    self._settle_locked(expired, False, "shutdown_expired")
                if not self._pending:
                    self._running = False
                    self._changed.notify_all()
                    return
                batch = [self._pending.popleft() for _ in range(min(self._batch_size, len(self._pending)))]
                self._inflight = len(batch)
            written = False
            for attempt in range(self._max_retries + 1):
                try:
                    callback([entry.item for entry in batch])
                except Exception as exc:
                    with self._changed:
                        self._last_error = type(exc).__name__
                        self._counts["write_failures"] += 1
                        if attempt >= self._max_retries or self._expired():
                            break
                        self._counts["retries"] += 1
                        wake = time.monotonic() + self._retry_delay * (2 ** attempt)
                        if self._close_deadline is not None:
                            wake = min(wake, self._close_deadline)
                        while (now := time.monotonic()) < wake and not self._expired():
                            self._changed.wait(wake - now)
                        if self._expired():
                            break
                else:
                    written = True
                    with self._changed:
                        self._last_error = None
                    break
            with self._changed:
                self._settle_locked(batch, written, None if written or not self._expired() else "shutdown_expired")
