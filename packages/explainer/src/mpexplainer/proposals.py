"""Host side of the ExplainTools proposal queue: settle queued drafts after each turn."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Any

from mpexplainer.tools_mcp import mcp_events_file

_MAX_SETTLE_BYTES = 8 * 1024 * 1024


class ProposalQueue:
    """Per-stream byte offsets over the append-only proposal files written by the tools server.

    Offsets are seeded with the current file sizes at startup, so proposals left by an earlier
    process are never replayed into a new turn. ``settle`` advances the offset and returns the
    queued events only when the turn succeeded.
    """

    def __init__(self, cache_dir: Path | str) -> None:
        self._cache_dir = Path(cache_dir)
        self._lock = threading.Lock()
        self._offsets: dict[str, int] = {}

    def _size(self, path: Path) -> int:
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    def mark(self, eid: str) -> None:
        """Start a turn: ignore anything already queued for this stream."""
        path = mcp_events_file(self._cache_dir, eid)
        with self._lock:
            self._offsets[eid] = self._size(path)

    def settle(self, eid: str, *, keep: bool) -> list[dict[str, Any]]:
        """Consume this stream's queued events; return them when ``keep`` is True, else discard."""
        path = mcp_events_file(self._cache_dir, eid)
        with self._lock:
            start = self._offsets.get(eid, 0)
            size = self._size(path)
            if size < start:
                start = 0
            end = min(size, start + _MAX_SETTLE_BYTES)
            data = b""
            if keep and end > start:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    data = os.pread(fd, end - start, start)
                finally:
                    os.close(fd)
                cut = data.rfind(b"\n") + 1
                data, end = data[:cut], start + cut
            self._offsets[eid] = end if keep else size
        events: list[dict[str, Any]] = []
        for line in data.splitlines():
            try:
                event = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(event, dict) and event.get("eid") == eid:
                events.append(event)
        return events
