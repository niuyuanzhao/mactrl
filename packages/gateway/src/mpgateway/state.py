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
from collections.abc import Callable
from itertools import count
from pathlib import Path
from typing import Any

from mpcore.cache import CoalescedWriter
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


class CoalescingJsonWriter(CoalescedWriter):
    """Bind the shared writer to a private JSON state document."""

    def __init__(self, path: Path | str | None, snapshot: Callable[[], Any], *, name: str,
                 indent: int | None = None, retry_seconds: float = 1.0) -> None:
        self.path = Path(path) if path is not None else None
        self._versions = count(1)
        self._name, self._indent = name, indent
        super().__init__(self._write, snapshot=snapshot, sync_mode=self.path is None, retry_seconds=retry_seconds)

    def _write(self, _version: int, value: Any) -> None:
        if self.path is None:
            return
        separators = None if self._indent is not None else (",", ":")
        data = json.dumps(value, indent=self._indent, ensure_ascii=False, separators=separators).encode("utf-8")
        try:
            write_file_locked(self.path, data, file_mode=0o600)
        except OSError as exc:
            if self.stats()["running"]:
                _LOGGER.warning("State writer %s failed: %s", self._name, type(exc).__name__)
            raise

    def changed(self, *, strict: bool = False) -> int:
        """Record a mutation and return its version, propagating strict inline errors."""
        version = next(self._versions)
        if self.path is not None:
            self.mark_dirty(version, strict=strict)
        return version

    def wait_written(self, version: int, timeout: float) -> bool:
        """Wait until this version or a newer snapshot is durable."""
        return self.path is None or version <= 0 or self.wait_for(version, timeout=timeout)

    def status(self) -> dict[str, Any]:
        """Persistence mode, pending flag and last error."""
        stats = self.stats()
        status = {"persisted": self.path is not None, "running": stats["running"], "pending": stats["pending"]}
        if stats["last_error"]:
            status["error"] = stats["last_error"]
        return status
