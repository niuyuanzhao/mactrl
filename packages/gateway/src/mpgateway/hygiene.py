"""Process hygiene: periodic background jobs, allocator trimming and data-directory sweeping."""

from __future__ import annotations

import ctypes
import fnmatch
import gc
import logging
import os
import platform
import re
import stat
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from mpcore.fs import write_file_locked
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_LOGGER = logging.getLogger(__name__)
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


class PeriodicJob:
    """Run one blocking callable on a dedicated daemon thread at a fixed or callable-chosen interval.

    The callable may return a float to override the next delay (for example a
    short catch-up interval). Failures are logged by exception type only and
    never stop the loop. ``paused`` defers runs, for example while the worker drains.
    """

    def __init__(
        self, name: str, fn: Callable[[], float | None], *, interval_s: float,
        initial_delay_s: float = 0.0, paused: Callable[[], bool] | None = None,
        pause_poll_s: float = 1.0,
    ) -> None:
        if not name or interval_s <= 0 or initial_delay_s < 0 or pause_poll_s <= 0:
            raise ValueError("periodic job needs a name, a positive interval and nonnegative delays")
        self._name = name
        self._fn = fn
        self._interval = interval_s
        self._initial = initial_delay_s
        self._paused = paused
        self._pause_poll = pause_poll_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running_now = False
        self._runs = self._failures = 0
        self._last_error: str | None = None
        self._last_run_at: float | None = None
        self._last_duration_ms: float | None = None

    def start(self) -> bool:
        with self._lock:
            if self._stop.is_set():
                return False
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name=f"mpgateway-{self._name}", daemon=True)
                self._thread.start()
            return True

    def stop(self, timeout: float = 3.0) -> bool:
        """Stop scheduling; join the thread within the timeout. A blocked run is abandoned, not killed."""
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.0, timeout))
            if thread.is_alive():
                _LOGGER.warning("Background job %s is still blocked at shutdown.", self._name)
                return False
        return True

    def run_once(self) -> float | None:
        """Run the callable synchronously once, recording the outcome; return its delay override."""
        started = time.monotonic()
        with self._lock:
            self._running_now = True
        try:
            delay = self._fn()
        except Exception as exc:
            with self._lock:
                self._failures += 1
                self._last_error = type(exc).__name__
            _LOGGER.warning("Background job %s failed: %s", self._name, type(exc).__name__)
            return None
        else:
            with self._lock:
                self._last_error = None
            return delay if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay > 0 else None
        finally:
            with self._lock:
                self._running_now = False
                self._runs += 1
                self._last_run_at = time.time()
                self._last_duration_ms = round((time.monotonic() - started) * 1000, 3)

    def status(self) -> dict[str, Any]:
        with self._lock:
            thread = self._thread
            if self._stop.is_set():
                state = "stopping" if thread is not None and thread.is_alive() else "stopped"
            else:
                state = "running" if thread is not None else "new"
            return {
                "name": self._name, "state": state, "active": int(self._running_now),
                "runs": self._runs, "failures": self._failures, "last_error": self._last_error,
                "last_run_at": self._last_run_at, "last_duration_ms": self._last_duration_ms,
            }

    def _loop(self) -> None:
        if self._initial and self._stop.wait(self._initial):
            return
        while not self._stop.is_set():
            if self._paused is not None and self._paused():
                self._stop.wait(self._pause_poll)
                continue
            delay = self.run_once()
            if self._stop.wait(self._interval if delay is None else delay):
                return


def _load_malloc_trim() -> Callable[[], None] | None:
    if platform.system() != "Linux" or platform.libc_ver()[0] != "glibc":
        return None
    try:
        libc = ctypes.CDLL("libc.so.6")
        trim = libc.malloc_trim
    except (OSError, AttributeError):
        return None
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int

    def run() -> None:
        gc.collect()
        trim(0)

    return run


class MallocTrimMiddleware:
    """Return freed glibc arenas to the OS after each fully delivered HTTP response.

    The trim runs in a worker thread after the final ``http.response.body``
    message, so it never delays response bytes. Concurrent completions skip
    rather than queue; an optional minimum interval rate-limits trims.
    Disabled on non-glibc platforms or when ``MPGATEWAY_MALLOC_TRIM`` is false.
    """

    def __init__(
        self, app: ASGIApp, *, enabled: bool | None = None, min_interval_s: float = 0.0,
        trim: Callable[[], None] | None = None,
    ) -> None:
        if min_interval_s < 0:
            raise ValueError("min_interval_s must be nonnegative")
        self._app = app
        if enabled is None:
            enabled = os.environ.get("MPGATEWAY_MALLOC_TRIM", "1").strip().lower() not in _FALSE_VALUES
        self._trim = (trim if trim is not None else _load_malloc_trim()) if enabled else None
        self._min_interval = min_interval_s
        self._busy = threading.Lock()
        self._last = 0.0
        self.trims = self.skipped = self.failures = 0

    @property
    def enabled(self) -> bool:
        return self._trim is not None

    def status(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "trims": self.trims, "skipped": self.skipped, "failures": self.failures}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._trim is None:
            await self._app(scope, receive, send)
            return

        async def deliver(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                await self._maybe_trim()

        await self._app(scope, receive, deliver)

    async def _maybe_trim(self) -> None:
        trim = self._trim
        if trim is None or time.monotonic() - self._last < self._min_interval or not self._busy.acquire(blocking=False):
            self.skipped += 1
            return
        try:
            self._last = time.monotonic()
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(trim)
            self.trims += 1
        except Exception as exc:
            self.failures += 1
            _LOGGER.warning("malloc_trim failed: %s", type(exc).__name__)
        finally:
            self._busy.release()


_SECRET_RE = re.compile(
    rb"""(?i)\b(passwo?r?d|passwd|secret|token|api[_-]?key|auth|ssh[_-]?pw|[a-z_]*_key)"""
    rb"""(\s*=\s*|\s+)(['"]?)([^\s'"&;,}]{3,})(['"]?)"""
)


def scrub_secret_assignments(line: bytes) -> bytes:
    """Mask ``KEY=value`` and ``KEY value`` credential shapes; JSON ``"key": value`` pairs are untouched."""
    return _SECRET_RE.sub(rb"\1\2\3***\5", line)


@dataclass(frozen=True)
class LogTrimRule:
    """Keep only the tail of an append-only log above a byte cap and mask credential assignments."""

    relative_path: str
    max_bytes: int
    keep_lines: int
    scrub: bool = True


@dataclass(frozen=True)
class SweepResult:
    files: int
    bytes: int


def _relative_inside(value: str) -> str:
    parts = Path(value).parts
    if not value or Path(value).is_absolute() or ".." in parts:
        raise ValueError("sweeper paths and patterns must stay inside the data directory")
    return value


class DataDirSweeper:
    """Delete stale files matching name patterns by mtime only and trim configured append-only logs."""

    def __init__(
        self, root: Path | str, *, patterns: Sequence[str] = (), max_age_s: float = 7 * 86400.0,
        log_rules: Sequence[LogTrimRule] = (), clock: Callable[[], float] = time.time,
    ) -> None:
        if max_age_s < 0:
            raise ValueError("max_age_s must be nonnegative")
        for pattern in patterns:
            if not pattern or "/" in pattern or pattern in (".", ".."):
                raise ValueError("sweep patterns match file names inside the data directory only")
        for rule in log_rules:
            _relative_inside(rule.relative_path)
            if rule.max_bytes <= 0 or rule.keep_lines <= 0:
                raise ValueError("log trim limits must be positive")
        self._root = Path(root)
        self._patterns = tuple(patterns)
        self._max_age = max_age_s
        self._log_rules = tuple(log_rules)
        self._clock = clock

    def sweep(self) -> SweepResult:
        """Run one blocking sweep; never follows symlinks and never touches files younger than max_age_s."""
        removed = freed = 0
        if self._max_age > 0 and self._patterns:
            now = self._clock()
            try:
                names = os.listdir(self._root)
            except FileNotFoundError:
                names = []
            for name in names:
                if not any(fnmatch.fnmatchcase(name, pattern) for pattern in self._patterns):
                    continue
                path = self._root / name
                try:
                    info = os.lstat(path)
                    if not stat.S_ISREG(info.st_mode) or now - info.st_mtime < self._max_age:
                        continue
                    os.unlink(path)
                except OSError:
                    continue
                removed += 1
                freed += info.st_size
        for rule in self._log_rules:
            saved = self._trim_log(rule)
            if saved is not None:
                removed += 1
                freed += saved
        return SweepResult(removed, freed)

    def run(self) -> None:
        result = self.sweep()
        if result.files:
            _LOGGER.info("Data directory sweep removed or rewrote %d item(s), freeing %d bytes.", result.files, result.bytes)

    def as_job(self, *, interval_s: float = 12 * 3600.0, paused: Callable[[], bool] | None = None) -> PeriodicJob:
        """Wrap this sweeper in a PeriodicJob that sweeps at startup and then every interval."""
        return PeriodicJob("data-dir-sweep", self.run, interval_s=interval_s, paused=paused)

    def _trim_log(self, rule: LogTrimRule) -> int | None:
        path = self._root / rule.relative_path
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                return None
            with open(path, "rb") as handle:
                lines = handle.readlines()
        except OSError:
            return None
        kept = lines[-rule.keep_lines:] if info.st_size > rule.max_bytes else lines
        if rule.scrub:
            kept = [scrub_secret_assignments(line) for line in kept]
        if kept == lines:
            return None
        data = b"".join(kept)
        try:
            write_file_locked(path, data, file_mode=stat.S_IMODE(info.st_mode))
        except OSError as exc:
            _LOGGER.warning("Log trim failed: %s", type(exc).__name__)
            return None
        return max(0, info.st_size - len(data))
