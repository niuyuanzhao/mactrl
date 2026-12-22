"""Old Claude Code client gate.

The upstream proxy rewrites the client fingerprint of native ``claude`` requests to a
measured baseline, so a client older than the baseline would silently receive answers
meant for a newer client. The gateway is the last hop that still sees the real client
version and refuses such requests. Every uncertainty (no baseline, unreadable baseline,
unknown user agent) lets the request through; only a provably older client is refused.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from mpcore.resource import ProjectedSnapshotLoader, ResourceRevision, ResourceSpec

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


def _project_baseline(revision: ResourceRevision) -> tuple[dict[str, Any] | None, tuple[int, int, int] | None]:
    """Validate baseline mapping and extract its parsed version in one atomic projection."""
    data = revision.value if isinstance(revision.value, dict) else None
    version = parse_client_version(data.get("user_agent")) if data is not None else None
    return data, version


class ClientBaseline:
    """Atomic snapshot reader of the measured client baseline (``claude-baseline.json``)."""

    def __init__(self, path: Path | str | None, *, enabled: bool = True) -> None:
        self.path = Path(path) if path is not None else None
        self.enabled = enabled
        self._lock = threading.Lock()
        self._background_active = False
        self.broken = False
        self._loader: ProjectedSnapshotLoader[tuple[dict[str, Any] | None, tuple[int, int, int] | None]] | None = (
            ProjectedSnapshotLoader(
                ResourceSpec(path=self.path, codec="json", reload_policy="current_required", optional=True),
                _project_baseline,
                default_factory=lambda: (None, None),
            )
            if self.path is not None
            else None
        )

    def set_background_mode(self, enabled: bool) -> None:
        """When enabled, ``load()`` returns the last published snapshot without sync disk I/O."""
        with self._lock:
            self._background_active = bool(enabled)

    def refresh(self) -> dict[str, Any] | None:
        """Reload the baseline document from disk and publish it atomically for request reads."""
        if self._loader is None:
            return None
        snapshot = self._loader.refresh()
        return snapshot.view[0] if snapshot.view is not None else None

    def _current_view(self) -> tuple[dict[str, Any] | None, tuple[int, int, int] | None]:
        if self._loader is None:
            return None, None
        with self._lock:
            bg = self._background_active
        snapshot = self._loader.load(cached_only=bg)
        return snapshot.view if snapshot.view is not None else (None, None)

    def load(self) -> dict[str, Any] | None:
        """The baseline document, or ``None`` when missing, not a regular file, or malformed."""
        return self._current_view()[0]

    def usable(self) -> bool:
        """Whether a baseline with a parseable user agent is available."""
        baseline, version = self._current_view()
        return bool(baseline) and version is not None

    def refusal(self, user_agent: str | None, channels: Iterable[str]) -> str | None:
        """Refusal text when the request may reach a native ``claude`` channel with an older client."""
        if not self.enabled or not user_agent or self.path is None:
            return None
        baseline, version = self._current_view()
        self.broken = not (bool(baseline) and version is not None)
        if self.broken or baseline is None:
            return None
        return gate_refusal(user_agent, baseline.get("user_agent"),
                            native_claude=any(channel == "claude" for channel in channels))

    def status(self) -> dict[str, Any]:
        """Gate status for operator views."""
        return {"enabled": self.enabled, "configured": self.path is not None, "usable": self.usable()}
