"""Old Claude Code client gate.

The upstream proxy rewrites the client fingerprint of native ``claude`` requests to a
measured baseline, so a client older than the baseline would silently receive answers
meant for a newer client. The gateway is the last hop that still sees the real client
version and refuses such requests. Every uncertainty (no baseline, unreadable baseline,
unknown user agent) lets the request through; only a provably older client is refused.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_UA_RE = re.compile(r"^claude-cli/(\d+)\.(\d+)\.(\d+)(?:\D|$)")


def parse_client_version(user_agent: str | None) -> tuple[int, int, int] | None:
    """``claude-cli/2.1.259 (external, cli)`` -> ``(2, 1, 259)``; anything else -> ``None``."""
    if not user_agent:
        return None
    match = _UA_RE.match(user_agent.strip())
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def gate_refusal(client_ua: str | None, baseline_ua: str | None, *, native_claude: bool = True,
                 enabled: bool = True) -> str | None:
    """Refusal text for a provably older client on a native ``claude`` route, else ``None``."""
    if not enabled or not native_claude:
        return None
    client = parse_client_version(client_ua)
    baseline = parse_client_version(baseline_ua)
    if client is None or baseline is None or client >= baseline:
        return None
    current = ".".join(str(x) for x in client)
    expected = ".".join(str(x) for x in baseline)
    return (
        f"Your Claude Code client is {current}, older than the gateway fingerprint baseline {expected}.\n"
        "The upstream would receive the baseline identity, so this client could get responses it does not\n"
        "understand. Update or respawn the client on the current binary, then retry.\n"
        "This refusal comes from the local gateway, not from Anthropic."
    )


class ClientBaseline:
    """mtime-cached reader of the measured client baseline (``claude-baseline.json``)."""

    def __init__(self, path: Path | str | None, *, enabled: bool = True) -> None:
        self.path = Path(path) if path is not None else None
        self.enabled = enabled
        self._lock = threading.Lock()
        self._cached: tuple[float, dict[str, Any] | None] | None = None
        self._published: dict[str, Any] | None = None
        self._background_active = False
        self.broken = False

    def set_background_mode(self, enabled: bool) -> None:
        """When enabled, ``load()`` returns the last published snapshot without sync disk I/O."""
        with self._lock:
            self._background_active = bool(enabled)

    def refresh(self) -> dict[str, Any] | None:
        """Reload the baseline document from disk and publish it for lock-free request reads."""
        if self.path is None:
            with self._lock:
                self._published = None
            return None
        try:
            if not self.path.is_file():
                with self._lock:
                    self._cached = None
                    self._published = None
                return None
            mtime = self.path.stat().st_mtime
        except OSError:
            with self._lock:
                self._published = None
            return None
        with self._lock:
            if self._cached is not None and self._cached[0] == mtime:
                self._published = self._cached[1]
                return self._cached[1]
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        value = data if isinstance(data, dict) else None
        with self._lock:
            self._cached = (mtime, value)
            self._published = value
        return value

    def load(self) -> dict[str, Any] | None:
        """The baseline document, or ``None`` when missing, not a regular file, or malformed."""
        if self.path is None:
            return None
        with self._lock:
            if self._background_active:
                return self._published
        return self.refresh()

    def usable(self) -> bool:
        """Whether a baseline with a parseable user agent is available."""
        baseline = self.load()
        return bool(baseline) and parse_client_version(baseline.get("user_agent")) is not None

    def refusal(self, user_agent: str | None, channels: Iterable[str]) -> str | None:
        """Refusal text when the request may reach a native ``claude`` channel with an older client."""
        if not self.enabled or not user_agent or self.path is None:
            return None
        baseline = self.load()
        self.broken = not (bool(baseline) and parse_client_version((baseline or {}).get("user_agent")) is not None)
        if self.broken:
            return None
        return gate_refusal(user_agent, (baseline or {}).get("user_agent"),
                            native_claude=any(channel == "claude" for channel in channels))

    def status(self) -> dict[str, Any]:
        """Gate status for operator views."""
        return {"enabled": self.enabled, "configured": self.path is not None, "usable": self.usable()}
