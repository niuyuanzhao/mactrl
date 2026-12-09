"""Coalescing persistence for small JSON state documents kept in memory.

Stores own their in-memory state and lock; they call ``changed()`` after each
mutation. Without a started writer the snapshot is written synchronously (tests and
one-shot tools); with ``start()`` a daemon thread writes the newest snapshot, so a
burst of mutations costs one atomic write. Writes go through
``mpcore.fs.write_file_locked`` (temp file + fsync + rename, mode 0600).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mpcore.fs import write_file_locked

_LOGGER = logging.getLogger(__name__)


def read_json_document(path: Path | None) -> tuple[Any, str | None]:
    """Read a JSON document: ``(value, None)``, ``(None, None)`` when missing, ``(None, error)`` when bad."""
    if path is None:
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as exc:
        return None, type(exc).__name__


class CoalescingJsonWriter:
    """Persist the latest snapshot of one in-memory JSON document."""

    def __init__(self, path: Path | str | None, snapshot: Callable[[], Any], *, name: str,
                 indent: int | None = None, retry_seconds: float = 1.0) -> None:
        self.path = Path(path) if path is not None else None
        self._snapshot = snapshot
        self._name = name
        self._indent = indent
        self._retry_seconds = retry_seconds
        self._cond = threading.Condition()
        self._version = 0
        self._written = 0
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False

    def _encode(self, value: Any) -> bytes:
        separators = None if self._indent is not None else (",", ":")
        return json.dumps(value, indent=self._indent, ensure_ascii=False, separators=separators).encode("utf-8")

    def _write(self, value: Any) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(self.path, self._encode(value), mode="atomic", file_mode=0o600)

    def changed(self, *, strict: bool = False) -> int:
        """Record a mutation; writes synchronously unless the background writer runs."""
        with self._cond:
            self._version += 1
            version = self._version
            background = self._thread is not None
            if background:
                self._cond.notify_all()
        if self.path is None or background:
            return version
        try:
            self._write(self._snapshot())
        except OSError as exc:
            with self._cond:
                self._error = type(exc).__name__
            if strict:
                raise
            return version
        with self._cond:
            self._written = max(self._written, version)
            self._error = None
        return version

    def start(self) -> bool:
        """Start the background writer thread (no-op without a path)."""
        if self.path is None:
            return False
        with self._cond:
            if self._thread is None:
                self._stopping = False
                self._thread = threading.Thread(target=self._run, name=f"{self._name}-writer", daemon=True)
                self._thread.start()
        return True

    def stop(self, timeout: float = 3.0) -> bool:
        """Flush the newest snapshot and stop the writer; True only when stopped and all versions are written."""
        with self._cond:
            thread = self._thread
            if thread is None:
                return self._written >= self._version or self.path is None
            self._stopping = True
            self._cond.notify_all()
        thread.join(timeout)
        if thread.is_alive():
            return False
        with self._cond:
            self._thread = None
            return self._written >= self._version or self.path is None

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._written >= self._version and not self._stopping:
                    self._cond.wait()
                if self._written >= self._version:
                    return
                version = self._version
            try:
                self._write(self._snapshot())
                error = None
            except OSError as exc:
                error = type(exc).__name__
                _LOGGER.warning("State writer %s failed: %s", self._name, error)
            with self._cond:
                self._error = error
                if error is None:
                    self._written = max(self._written, version)
                    self._cond.notify_all()
                elif self._stopping:
                    return
            if error is not None:
                time.sleep(self._retry_seconds)

    def wait_written(self, version: int, timeout: float) -> bool:
        """Wait until ``version`` is durable; synchronous mode reports the last write result."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._written < version and self._thread is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._written >= version or self.path is None

    def status(self) -> dict[str, Any]:
        """Persistence mode, pending flag and last error."""
        with self._cond:
            status: dict[str, Any] = {
                "persisted": self.path is not None, "running": self._thread is not None,
                "pending": self._written < self._version,
            }
            if self._error:
                status["error"] = self._error
            return status
