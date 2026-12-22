"""Content-addressed disk caching, single-flight observation, and bounded concurrency."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from mpcore.fs import _write_atomic, file_lock

T = TypeVar("T")


@dataclass(frozen=True)
class EvictionEntry:
    """An adapter's observed cache path, byte charge, recency, and eviction eligibility."""

    path: Path
    size: int
    last_used: float
    evictable: bool = True


def select_evictions_under_budget(
    entries: Iterable[EvictionEntry], *, max_bytes: int, max_age: float | None = None, now: float | None = None,
) -> list[EvictionEntry]:
    """Select expired then least-recent entries, without touching paths or evicting protected work."""
    if max_bytes < 0 or (max_age is not None and max_age < 0):
        raise ValueError("Eviction budgets must be nonnegative")
    observed = list(entries)
    if any(entry.size < 0 for entry in observed):
        raise ValueError("Eviction entry sizes must be nonnegative")
    cutoff = None if max_age is None else (time.time() if now is None else now) - max_age
    charge = sum(entry.size for entry in observed)
    selected = []
    for entry in sorted(observed, key=lambda entry: (entry.last_used, entry.path)):
        if not entry.evictable:
            continue
        if (cutoff is not None and entry.last_used < cutoff) or charge > max_bytes:
            selected.append(entry)
            charge -= entry.size
    return selected


class ArtifactEntry(BaseModel):
    key: str
    path: str
    size: int
    created_at: float
    meta: dict[str, Any] = {}


class ArtifactCache:
    """Content-addressed disk cache backed by a locked JSON index and immutable keys."""

    def __init__(self, root: Path | str, namespace: str, max_bytes: int | None = None) -> None:
        if not namespace or "/" in namespace or "\\" in namespace or namespace in (".", ".."):
            raise ValueError("namespace must be a single path segment")
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be nonnegative")
        self._dir = Path(root) / namespace
        self._blobs = self._dir / "blobs"
        self._index_path = self._dir / "index.json"
        self._lock_path = self._dir / ".cache.lock"
        self._max_bytes = max_bytes
        self._guard = threading.Lock()
        self._inflight: dict[str, _BuildSlot] = {}
        self._generations: dict[str, int] = {}

    def lookup(self, key: str) -> ArtifactEntry | None:
        key = self._check_key(key)
        entry = self._read_index().get(key)
        if entry is None:
            return None
        return self._verified_entry(key, entry)

    def publish(
        self,
        key: str,
        data_or_builder: bytes | Callable[[], bytes],
        *,
        meta: dict[str, Any] | None = None,
    ) -> ArtifactEntry:
        key = self._check_key(key)
        while True:
            slot, owner, start_gen = self._acquire_slot(key)
            if not owner:
                slot.done.wait()
                if slot.error is not None:
                    raise slot.error
                assert slot.entry is not None
                with self._guard:
                    current_gen = self._generations.get(key, 0)
                if current_gen != slot.generation:
                    continue
                verified = self.lookup(key)
                if verified is not None:
                    return verified
                continue
            try:
                existing = self.lookup(key)
                if existing is not None:
                    with self._guard:
                        if self._generations.get(key, 0) == start_gen:
                            slot.entry = existing
                            return existing
                data = data_or_builder() if callable(data_or_builder) else data_or_builder
                if not isinstance(data, (bytes, bytearray, memoryview)):
                    raise TypeError("artifact payload must be bytes")
                payload = bytes(data)
                meta_copy = dict(meta) if meta is not None else {}
                blob = self._blob_path(key)
                self._blobs.mkdir(parents=True, exist_ok=True)
                with file_lock(self._lock_path):
                    with self._guard:
                        invalidated = self._generations.get(key, 0) != start_gen
                    if invalidated:
                        # An invalidation landed while building; loop and re-check cleanly.
                        slot.generation = -1
                        slot.entry = ArtifactEntry(
                            key=key,
                            path=str(blob),
                            size=len(payload),
                            created_at=time.time(),
                            meta=meta_copy,
                        )
                    else:
                        index = self._read_index()
                        existing_entry = self._verified_entry(key, index[key]) if key in index else None
                        if existing_entry is not None:
                            entry = existing_entry
                        else:
                            _write_atomic(blob, payload, file_mode=None)
                            entry = ArtifactEntry(
                                key=key,
                                path=str(blob),
                                size=len(payload),
                                created_at=time.time(),
                                meta=meta_copy,
                            )
                            index[key] = entry
                            self._write_index(index)
                        slot.entry = entry
                        return entry
            except BaseException as exc:
                slot.error = exc
                raise
            finally:
                with self._guard:
                    if self._inflight.get(key) is slot:
                        self._inflight.pop(key, None)
                slot.done.set()

    def invalidate(self, keys: Iterable[str]) -> int:
        targets = [self._check_key(key) for key in keys]
        if not targets:
            return 0
        unique_targets = set(targets)
        with self._guard:
            for key in unique_targets:
                self._generations[key] = self._generations.get(key, 0) + 1
        if not self._dir.exists():
            return 0
        with file_lock(self._lock_path):
            with self._guard:
                for key in unique_targets:
                    self._generations[key] = self._generations.get(key, 0) + 1
            index = self._read_index()
            removed = 0
            for key in unique_targets:
                entry = index.pop(key, None)
                if entry is not None:
                    removed += 1
                self._unlink_quiet(self._blob_path(key))
            if removed:
                self._write_index(index)
            return removed

    def sweep(self) -> int:
        if not self._dir.exists():
            return 0
        with file_lock(self._lock_path):
            index = self._read_index()
            invalid = [k for k, entry in index.items() if self._verified_entry(k, entry) is None]
            for key in invalid:
                index.pop(key, None)
            evicted = 0
            if self._max_bytes is not None:
                total = sum(entry.size for entry in index.values())
                for entry in sorted(index.values(), key=lambda e: (e.created_at, e.key)):
                    if total <= self._max_bytes:
                        break
                    index.pop(entry.key, None)
                    total -= entry.size
                    evicted += 1
                    with self._guard:
                        self._generations[entry.key] = self._generations.get(entry.key, 0) + 1
                    self._unlink_quiet(self._blob_path(entry.key))
            if invalid or evicted:
                self._write_index(index)
            live_paths = {self._blob_path(key).resolve() for key in index}
            if self._blobs.exists():
                for child in self._blobs.iterdir():
                    if child.is_file() and child.resolve() not in live_paths:
                        self._unlink_quiet(child)
            return evicted

    def _acquire_slot(self, key: str) -> tuple[_BuildSlot, bool, int]:
        with self._guard:
            gen = self._generations.get(key, 0)
            slot = self._inflight.get(key)
            if slot is not None and slot.generation == gen:
                return slot, False, gen
            slot = _BuildSlot(generation=gen)
            self._inflight[key] = slot
            return slot, True, gen

    def _blob_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self._blobs / f"{digest}.bin"

    def _verified_entry(self, key: str, entry: ArtifactEntry) -> ArtifactEntry | None:
        if entry.key != key:
            return None
        canonical = self._blob_path(key)
        try:
            entry_resolved = Path(entry.path).resolve()
            canonical_resolved = canonical.resolve()
        except OSError:
            return None
        if entry_resolved != canonical_resolved:
            return None
        try:
            st = os.lstat(canonical)
        except OSError:
            return None
        if not os.path.isfile(canonical) or os.path.islink(canonical) or st.st_size != entry.size:
            return None
        return entry

    def _read_index(self) -> dict[str, ArtifactEntry]:
        if not self._index_path.exists():
            return {}
        raw = json.loads(self._index_path.read_text(encoding="utf-8"))
        return {k: ArtifactEntry.model_validate(v) for k, v in raw.items()}

    def _write_index(self, index: dict[str, ArtifactEntry]) -> None:
        payload = json.dumps(
            {k: v.model_dump() for k, v in index.items()},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        _write_atomic(self._index_path, payload, file_mode=None)

    @staticmethod
    def _check_key(key: str) -> str:
        if not isinstance(key, str) or not key:
            raise ValueError("artifact key must be a nonempty string")
        return key

    @staticmethod
    def _unlink_quiet(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            return


@dataclass
class _BuildSlot:
    generation: int = 0
    done: threading.Event = field(default_factory=threading.Event)
    entry: ArtifactEntry | None = None
    error: BaseException | None = None


class ObservedValue(BaseModel):
    value: Any
    generation: int
    observed_at: float
    cached: bool


@dataclass
class _KeyObservation:
    generation: int = 0
    cached: ObservedValue | None = None
    inflight: asyncio.Task[ObservedValue] | None = None
    inflight_generation: int = -1


class ObservedSource:
    """Async single-flight probe with monotonic TTL and generation-based invalidation."""

    def __init__(
        self,
        probe_fn: Callable[[str], Awaitable[Any]],
        ttl_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0:
            raise ValueError("ttl_seconds must be nonnegative")
        self._probe_fn = probe_fn
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._keys: dict[str, _KeyObservation] = {}

    async def get(self, key: str = "default", *, force: bool = False) -> ObservedValue:
        state = self._keys.setdefault(key, _KeyObservation())
        now = self._clock()
        if (
            not force
            and self._ttl_seconds > 0
            and state.cached is not None
            and state.cached.generation == state.generation
            and (now - state.cached.observed_at) < self._ttl_seconds
        ):
            return state.cached.model_copy(update={"cached": True})
        if (
            state.inflight is not None
            and not state.inflight.done()
            and state.inflight_generation == state.generation
        ):
            task = state.inflight
        else:
            generation = state.generation
            task = asyncio.create_task(self._run_probe(key, state, generation))
            state.inflight = task
            state.inflight_generation = generation
            task.add_done_callback(lambda done_task, st=state: self._finalize_probe(st, done_task))
        return await asyncio.shield(task)

    def invalidate(self, key: str = "default") -> int:
        state = self._keys.setdefault(key, _KeyObservation())
        state.generation += 1
        state.cached = None
        return state.generation

    @staticmethod
    def _finalize_probe(state: _KeyObservation, task: asyncio.Task[ObservedValue]) -> None:
        if state.inflight is task:
            state.inflight = None
            state.inflight_generation = -1
        if not task.cancelled():
            # Mark any exception retrieved so orphaned probes never trigger unhandled-task warnings.
            task.exception()

    async def _run_probe(self, key: str, state: _KeyObservation, generation: int) -> ObservedValue:
        task = asyncio.current_task()
        try:
            value = await self._probe_fn(key)
            result = ObservedValue(
                value=value,
                generation=generation,
                observed_at=self._clock(),
                cached=False,
            )
            if state.generation == generation and self._ttl_seconds > 0:
                state.cached = result
            return result
        finally:
            if state.inflight is task:
                state.inflight = None
                state.inflight_generation = -1


class PoolBusyError(RuntimeError):
    """No work slot is immediately available."""


class PoolClosedError(RuntimeError):
    """The work pool no longer accepts jobs."""


class WorkPool:
    """Bounded thread pool with waiting or fail-fast admission and per-call deadlines."""

    def __init__(self, max_workers: int = 4, queue_capacity: int = 32) -> None:
        if max_workers <= 0 or queue_capacity < 0:
            raise ValueError("max_workers must be positive and queue_capacity nonnegative")
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._capacity = max_workers + queue_capacity
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._slots: asyncio.Semaphore | None = None
        self._closed = False
        self._active = self._pending = 0

    @property
    def active_count(self) -> int:
        """Return the number of functions currently running on worker threads."""
        with self._guard:
            return self._active

    @property
    def pending_count(self) -> int:
        """Return all outstanding submitted jobs, including jobs already running."""
        with self._guard:
            return self._pending

    async def submit(
        self,
        fn: Callable[..., T],
        *args: Any,
        timeout: float | None = None,
        on_settled: Callable[[bool], None] | None = None,
    ) -> T:
        """Wait for admission and completion within the caller's timeout."""
        return await self._submit(fn, args, timeout, on_settled, fail_fast=False)

    async def try_submit(
        self,
        fn: Callable[..., T],
        *args: Any,
        timeout: float | None = None,
        on_settled: Callable[[bool], None] | None = None,
    ) -> T:
        """Submit without waiting for admission; raise PoolBusyError or PoolClosedError on refusal."""
        return await self._submit(fn, args, timeout, on_settled, fail_fast=True)

    async def _submit(self, fn, args, timeout, on_settled, *, fail_fast: bool):
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be nonnegative")
        loop = asyncio.get_running_loop()
        slots = self._ensure_slots(loop)
        raw_future = None

        def job():
            with self._guard:
                self._active += 1
            try:
                return fn(*args)
            finally:
                with self._guard:
                    self._active -= 1

        def settled(done_future):
            with self._guard:
                self._pending -= 1
            try:
                loop.call_soon_threadsafe(slots.release)
            except RuntimeError:
                pass  # The owning loop can close before an abandoned worker finishes.
            if on_settled is not None:
                on_settled(not done_future.cancelled())

        try:
            async with asyncio.timeout(timeout):
                if self._closed:
                    raise PoolClosedError("work pool is shut down")
                if fail_fast and slots.locked():
                    raise PoolBusyError("work pool is full")
                # Semaphore.acquire does not suspend when unlocked in this event loop.
                await slots.acquire()
                try:
                    with self._guard:
                        if self._closed:
                            raise PoolClosedError("work pool is shut down")
                        raw_future = self._executor.submit(job)
                        self._pending += 1
                except BaseException:
                    slots.release()
                    raise
                raw_future.add_done_callback(settled)
                wrapped = asyncio.wrap_future(raw_future, loop=loop)
                wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())
                return await asyncio.shield(wrapped)
        except BaseException:
            if raw_future is not None:
                raw_future.cancel()
            elif on_settled is not None:
                on_settled(False)
            raise

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = False) -> None:
        """Stop admission and optionally wait for outstanding executor work."""
        with self._guard:
            self._closed = True
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    def _ensure_slots(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        with self._guard:
            if self._slots is None:
                self._loop = loop
                self._slots = asyncio.Semaphore(self._capacity)
            elif self._loop is not loop:
                raise RuntimeError("work pool is bound to another event loop")
            return self._slots


_NO_SNAPSHOT = object()


class CoalescedWriter:
    """Serialize versioned publication with eager or lazy snapshots.

    With ``snapshot``, writes run inline until ``start()`` and after ``stop()``;
    ``snapshot_fn`` retains deferred publication before the first start.
    """

    def __init__(
        self,
        flush_fn: Callable[[int, Any], None],
        *,
        debounce_seconds: float = 0.0,
        max_wait_seconds: float | None = None,
        snapshot_fn: Callable[[], Any] | None = None,
        sync_mode: bool = False,
        retry_seconds: float | None = None,
        snapshot: Callable[[], Any] | None = None,
    ) -> None:
        if debounce_seconds < 0:
            raise ValueError("debounce_seconds must be nonnegative")
        if max_wait_seconds is not None and max_wait_seconds < 0:
            raise ValueError("max_wait_seconds must be nonnegative")
        if retry_seconds is not None and retry_seconds <= 0:
            raise ValueError("retry_seconds must be positive")
        if snapshot is not None and snapshot_fn is not None:
            raise TypeError("specify only one snapshot supplier")
        self._flush_fn = flush_fn
        self._snapshot_fn = snapshot if snapshot is not None else snapshot_fn
        self._sync_mode = sync_mode
        self._inline_when_stopped = sync_mode or snapshot_fn is None
        self._retry = retry_seconds if retry_seconds is not None else (1.0 if self._snapshot_fn is not None else None)
        self._legacy = self._snapshot_fn is None and not sync_mode and retry_seconds is None
        self._debounce = debounce_seconds
        self._max_wait = max_wait_seconds
        self._cond = threading.Condition()
        self._pending_version: int | None = None
        self._pending_snapshot: Any = None
        self._failed_version: int | None = None
        self._failed_snapshot: Any = None
        self._flush_after = 0.0
        self._first_dirty_at: float | None = None
        self._latest_version = -1
        self._flushed_version = -1
        self._in_flight = False
        self._flush_now = False
        self._closed = False
        self._marks = 0
        self._flushes = 0
        self._coalesced = 0
        self._failures = 0
        self._last_error: BaseException | None = None
        self._thread: threading.Thread | None = None
        self._worker_state: Literal["idle", "running", "stopping"] = "idle"
        if not sync_mode and self._snapshot_fn is None:
            self.start()

    @property
    def last_error(self) -> str | None:
        """Return the last failure's type without leaking stored data or paths."""
        with self._cond:
            return type(self._last_error).__name__ if self._last_error is not None else None

    def start(self) -> bool:
        """Start or restart, unless closed, explicitly synchronous, or still stopping."""
        with self._cond:
            if self._closed or self._sync_mode:
                return False
            if self._thread is not None and self._thread.is_alive():
                return self._worker_state == "running"
            self._worker_state = "running"
            if self._failed_version is not None:
                self._pending_version, self._pending_snapshot = self._failed_version, self._failed_snapshot
                self._failed_version = None
                self._failed_snapshot = None
            self._thread = threading.Thread(target=self._run, name="mpcore-coalesced-writer", daemon=True)
            self._thread.start()
            return True

    def mark_dirty(self, version: int, snapshot: Any = _NO_SNAPSHOT, *, strict: bool = False) -> None:
        """Record a version; in inline mode, ``strict`` propagates its write error."""
        if snapshot is _NO_SNAPSHOT and self._snapshot_fn is None:
            raise TypeError("mark_dirty requires a snapshot without a snapshot supplier")
        with self._cond:
            if self._closed:
                raise RuntimeError("coalesced writer is closed")
            if version <= self._latest_version:
                return
            now = time.monotonic()
            if self._pending_version is not None:
                self._coalesced += 1
            else:
                self._first_dirty_at = now
            self._marks += 1
            self._latest_version = version
            self._pending_version = version
            self._pending_snapshot = snapshot
            self._failed_version = None
            self._failed_snapshot = None
            deadline = now + self._debounce
            if self._max_wait is not None and self._first_dirty_at is not None:
                deadline = min(deadline, self._first_dirty_at + self._max_wait)
            self._flush_after = deadline
            inline = self._inline_when_stopped and self._worker_state == "idle"
            self._cond.notify_all()
        if inline:
            self._run(synchronous=True, through=version, strict=strict)

    def wait_for(self, version: int, timeout: float = 5.0) -> bool:
        """Wait for this version or a newer superseding snapshot to become durable."""
        if timeout < 0:
            raise ValueError("timeout must be nonnegative")
        with self._cond:
            self._cond.wait_for(
                lambda: self._flushed_version >= version or (self._closed and not self._has_work()),
                timeout=timeout,
            )
            return self._flushed_version >= version

    def _has_work(self) -> bool:
        return self._in_flight or self._pending_version is not None

    def drain(self, timeout: float = 5.0) -> bool:
        """Flush through the observed version; legacy eager callers retain failure exceptions."""
        if timeout < 0:
            raise ValueError("timeout must be nonnegative")
        deadline = time.monotonic() + timeout
        with self._cond:
            target = self._latest_version
            if self._flushed_version >= target:
                return True
            if not self._closed and self._failed_version is not None:
                if not self._has_work():
                    self._pending_version, self._pending_snapshot = self._failed_version, self._failed_snapshot
                self._failed_version = None
                self._failed_snapshot = None
            self._flush_now = True
            self._cond.notify_all()
            inline = self._inline_when_stopped and self._worker_state == "idle"
            if not inline and self._worker_state == "idle":
                self.start()
        if inline:
            self._run(synchronous=True, through=target)
        with self._cond:
            while self._flushed_version < target:
                if (self._last_error is not None or self._closed) and not self._has_work():
                    if self._legacy and self._last_error is not None:
                        raise self._last_error
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self._legacy:
                        raise TimeoutError(f"timed out draining version {target}")
                    return False
                self._cond.wait(remaining)
            return True

    def stats(self) -> dict[str, Any]:
        """Report version, coalescing, and failure counters."""
        with self._cond:
            error = self._last_error
            return {
                "marks": self._marks,
                "flushes": self._flushes,
                "coalesced": self._coalesced,
                "failures": self._failures,
                "latest_version": self._latest_version,
                "flushed_version": self._flushed_version,
                "pending": self._has_work() if self._legacy else self._latest_version > self._flushed_version,
                "closed": self._closed,
                "running": self._worker_state != "idle",
                "last_error": None if error is None else str(error) if self._legacy else type(error).__name__,
            }

    def stop(self, timeout: float = 5.0) -> bool:
        """Flush pending work and stop; a timeout leaves the old worker owned until it exits."""
        if timeout < 0:
            raise ValueError("timeout must be nonnegative")
        deadline = time.monotonic() + timeout
        with self._cond:
            if self._worker_state == "idle" and not self._inline_when_stopped and self._pending_version is not None:
                self.start()
            self._inline_when_stopped = True
            thread = self._thread
            if self._worker_state == "running":
                self._worker_state = "stopping"
                self._cond.notify_all()
        if thread is threading.current_thread():
            return False
        if thread is not None:
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        with self._cond:
            self._cond.wait_for(lambda: not self._has_work(), max(0.0, deadline - time.monotonic()))
            return self._worker_state == "idle" and self._flushed_version >= self._latest_version

    def close(self, timeout: float = 5.0) -> None:
        """Stop accepting work, attempt a final flush, and report closing errors."""
        if timeout < 0:
            raise ValueError("timeout must be nonnegative")
        with self._cond:
            if not self._inline_when_stopped and self._pending_version is not None:
                self.start()
            self._closed = True
            self._cond.notify_all()
        if not self.stop(timeout):
            with self._cond:
                if self._last_error is not None and not self._has_work():
                    raise self._last_error
            raise TimeoutError("timed out closing coalesced writer")

    def _run(self, *, synchronous: bool = False, through: int = -1, strict: bool = False) -> None:
        while True:
            with self._cond:
                if synchronous and self._flushed_version >= through:
                    return
                final = self._closed or self._worker_state == "stopping"
                if self._in_flight or self._pending_version is None:
                    if not self._in_flight and (synchronous or final):
                        if not synchronous:
                            self._worker_state = "idle"
                            self._cond.notify_all()
                        elif strict and self._failed_version is not None and self._failed_version >= through:
                            assert self._last_error is not None
                            raise self._last_error
                        return
                    self._cond.wait()
                    continue
                wait = self._flush_after - time.monotonic()
                if not (synchronous or self._flush_now or final) and wait > 0:
                    self._cond.wait(wait)
                    continue
                version, snapshot = self._pending_version, self._pending_snapshot
                self._pending_version = None
                self._pending_snapshot = None
                self._first_dirty_at = None
                self._in_flight = True
            error: BaseException | None = None
            try:
                # Neither supplier nor flush runs under the condition: callers may mark dirty
                # while holding the same domain lock that the supplier needs to take.
                payload = snapshot
                if snapshot is _NO_SNAPSHOT:
                    assert self._snapshot_fn is not None
                    payload = self._snapshot_fn()
                self._flush_fn(version, payload)
            except BaseException as exc:
                error = exc
            with self._cond:
                self._in_flight = False
                self._last_error = error
                if error is None:
                    self._flushes += 1
                    self._flushed_version = version
                else:
                    self._failures += 1
                    if self._pending_version is None:
                        if self._retry is not None and not (self._flush_now or self._closed or synchronous
                                                             or self._worker_state == "stopping"):
                            self._pending_version, self._pending_snapshot = version, snapshot
                            self._flush_after = time.monotonic() + self._retry
                        else:
                            self._failed_version, self._failed_snapshot = version, snapshot
                if self._pending_version is None:
                    self._flush_now = False
                self._cond.notify_all()
            if synchronous and strict and error is not None:
                raise error
