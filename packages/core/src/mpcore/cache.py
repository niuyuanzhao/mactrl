"""Content-addressed disk caching, single-flight observation, and bounded concurrency."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from mpcore.fs import _write_atomic, file_lock

T = TypeVar("T")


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


class WorkPool:
    """Bounded thread pool with semaphore admission control and per-call deadlines."""

    def __init__(self, max_workers: int = 4, queue_capacity: int = 32) -> None:
        if max_workers <= 0 or queue_capacity < 0:
            raise ValueError("max_workers must be positive and queue_capacity nonnegative")
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._capacity = max_workers + queue_capacity
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._slots: asyncio.Semaphore | None = None
        self._closed = False

    async def submit(
        self,
        fn: Callable[..., T],
        *args: Any,
        timeout: float | None = None,
        on_settled: Callable[[bool], None] | None = None,
    ) -> T:
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be nonnegative")
        loop = asyncio.get_running_loop()
        slots = self._ensure_slots(loop)
        if self._closed:
            if on_settled is not None:
                on_settled(False)
            raise RuntimeError("work pool is shut down")
        submitted = False
        raw_future = None
        try:
            async with asyncio.timeout(timeout):
                await slots.acquire()
                try:
                    if self._closed:
                        raise RuntimeError("work pool is shut down")
                    raw_future = self._executor.submit(fn, *args)
                    submitted = True
                except BaseException:
                    slots.release()
                    raise

                def _on_raw_done(done_future: Any) -> None:
                    try:
                        loop.call_soon_threadsafe(slots.release)
                    except RuntimeError:
                        pass
                    if on_settled is not None:
                        on_settled(not done_future.cancelled())

                raw_future.add_done_callback(_on_raw_done)
                wrapped = asyncio.wrap_future(raw_future, loop=loop)
                wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())
                return await asyncio.shield(wrapped)
        except BaseException:
            if raw_future is not None:
                raw_future.cancel()
            elif not submitted and on_settled is not None:
                on_settled(False)
            raise

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = False) -> None:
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


class CoalescedWriter:
    """Coalesces versioned snapshots onto one background worker thread."""

    def __init__(
        self,
        flush_fn: Callable[[int, Any], None],
        *,
        debounce_seconds: float = 0.0,
        max_wait_seconds: float | None = None,
    ) -> None:
        if debounce_seconds < 0:
            raise ValueError("debounce_seconds must be nonnegative")
        if max_wait_seconds is not None and max_wait_seconds < 0:
            raise ValueError("max_wait_seconds must be nonnegative")
        self._flush_fn = flush_fn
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
        self._thread = threading.Thread(target=self._run, name="mpcore-coalesced-writer", daemon=True)
        self._thread.start()

    def mark_dirty(self, version: int, snapshot: Any) -> None:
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
            self._cond.notify_all()

    def drain(self, timeout: float = 5.0) -> None:
        if timeout < 0:
            raise ValueError("timeout must be nonnegative")
        deadline = time.monotonic() + timeout
        with self._cond:
            target = self._latest_version
            if target < 0:
                return
            if self._flushed_version < target and self._pending_version is None and not self._in_flight:
                if self._failed_version is not None:
                    self._pending_version = self._failed_version
                    self._pending_snapshot = self._failed_snapshot
                    self._failed_version = None
                    self._failed_snapshot = None
                    self._last_error = None
            self._flush_now = True
            self._cond.notify_all()
            while self._flushed_version < target:
                if self._last_error is not None and not self._in_flight and self._pending_version is None:
                    raise self._last_error
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out draining version {target}")
                self._cond.wait(remaining)

    def stats(self) -> dict[str, Any]:
        with self._cond:
            return {
                "marks": self._marks,
                "flushes": self._flushes,
                "coalesced": self._coalesced,
                "failures": self._failures,
                "latest_version": self._latest_version,
                "flushed_version": self._flushed_version,
                "pending": self._pending_version is not None or self._in_flight,
                "closed": self._closed,
                "last_error": str(self._last_error) if self._last_error is not None else None,
            }

    def close(self, timeout: float = 5.0) -> None:
        if timeout < 0:
            raise ValueError("timeout must be nonnegative")
        deadline = time.monotonic() + timeout
        with self._cond:
            self._closed = True
            self._flush_now = True
            self._cond.notify_all()
        remaining = max(0.0, deadline - time.monotonic())
        self._thread.join(remaining)
        if self._thread.is_alive():
            raise TimeoutError("timed out closing coalesced writer")
        with self._cond:
            if self._last_error is not None and self._flushed_version < self._latest_version:
                raise self._last_error

    def _run(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._pending_version is not None:
                        wait = 0.0 if (self._flush_now or self._closed) else self._flush_after - time.monotonic()
                        if wait <= 0:
                            break
                        self._cond.wait(wait)
                        continue
                    if self._closed:
                        self._cond.notify_all()
                        return
                    self._flush_now = False
                    self._cond.wait()
                version = self._pending_version
                snapshot = self._pending_snapshot
                self._pending_version = None
                self._pending_snapshot = None
                self._first_dirty_at = None
                self._in_flight = True
            error: BaseException | None = None
            try:
                self._flush_fn(version, snapshot)
            except BaseException as exc:
                error = exc
            with self._cond:
                self._in_flight = False
                if error is None:
                    self._flushes += 1
                    self._flushed_version = version
                    self._last_error = None
                    if self._failed_version is not None and self._failed_version <= version:
                        self._failed_version = None
                        self._failed_snapshot = None
                else:
                    self._failures += 1
                    self._last_error = error
                    if self._pending_version is None:
                        self._failed_version = version
                        self._failed_snapshot = snapshot
                if self._pending_version is None:
                    self._flush_now = False
                self._cond.notify_all()


@dataclass
class _KeyLane:
    items: deque[tuple[Callable[[], Awaitable[Any]], asyncio.Future[Any]]] = field(default_factory=deque)
    worker: asyncio.Task[None] | None = None
    running: bool = False


class KeyedQueue:
    """Per-key serialized async FIFO queue with concurrent independent keys."""

    def __init__(self) -> None:
        self._lanes: dict[Any, _KeyLane] = {}
        self._closed = False

    def enqueue(self, key: Any, coro_factory: Callable[[], Awaitable[T]]) -> asyncio.Future[T]:
        if self._closed:
            raise RuntimeError("keyed queue is closed")
        loop = asyncio.get_running_loop()
        result: asyncio.Future[T] = loop.create_future()
        lane = self._lanes.get(key)
        if lane is None:
            lane = _KeyLane()
            self._lanes[key] = lane
        lane.items.append((coro_factory, result))
        if not lane.running and (lane.worker is None or lane.worker.done()):
            lane.running = True
            worker = loop.create_task(self._drain_lane(key, lane))
            if not worker.done():
                lane.worker = worker
        return result

    async def drain(self, key: Any = None) -> None:
        current = asyncio.current_task()
        while True:
            if key is not None:
                lane = self._lanes.get(key)
                if lane is not None and lane.worker is current and current is not None:
                    raise RuntimeError("cannot drain KeyedQueue from inside its own lane")
                workers = [lane.worker] if lane is not None and lane.worker is not None and not lane.worker.done() else []
            else:
                for lane in self._lanes.values():
                    if lane.worker is current and current is not None:
                        raise RuntimeError("cannot drain KeyedQueue from inside its own lane")
                workers = [lane.worker for lane in self._lanes.values() if lane.worker is not None and not lane.worker.done()]
            if not workers:
                return
            await asyncio.gather(*(asyncio.shield(worker) for worker in workers), return_exceptions=True)

    async def close(self) -> None:
        self._closed = True
        lanes = list(self._lanes.values())
        workers: list[asyncio.Task[None]] = []
        for lane in lanes:
            while lane.items:
                _, future = lane.items.popleft()
                if not future.done():
                    future.cancel()
            if lane.worker is not None and not lane.worker.done():
                lane.worker.cancel()
                workers.append(lane.worker)
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._lanes.clear()

    async def _drain_lane(self, key: Any, lane: _KeyLane) -> None:
        current = asyncio.current_task()
        if current is not None:
            lane.worker = current
        try:
            while lane.items:
                factory, future = lane.items.popleft()
                if future.cancelled():
                    continue
                try:
                    value = await factory()
                except asyncio.CancelledError:
                    if not future.done():
                        future.cancel()
                    if self._closed:
                        raise
                except BaseException as exc:
                    if not future.done():
                        future.set_exception(exc)
                else:
                    if not future.done():
                        future.set_result(value)
        finally:
            while self._closed and lane.items:
                _, pending = lane.items.popleft()
                if not pending.done():
                    pending.cancel()
            lane.running = False
            if lane.worker is current:
                lane.worker = None
            if not lane.items and self._lanes.get(key) is lane:
                self._lanes.pop(key, None)
