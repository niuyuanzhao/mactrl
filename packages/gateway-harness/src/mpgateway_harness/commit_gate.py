"""Rollbackable pre-commit streaming gate for speculative routing & TTFT optimization.

Sits directly at the output boundary of ``StreamToolFilter`` so an upstream
candidate (e.g. a fast/offload candidate racing a parallel classifier, or a
primary candidate under first-segment health inspection) can stream at full
speed into a bounded, discardable pre-commit buffer:

- Before ``COMMITTED``: zero bytes have reached the frontend. Calling ``abort()``
  discards every held event, reclaims 100% of buffer memory, and prevents any
  continuation plans from being registered — enabling completely transparent
  candidate failover or tier upgrade/downgrade.
- At ``COMMITTED`` (triggered by external approval, passing first-segment health,
  or reaching ``max_hold_ms`` / ``max_hold_bytes``): immediately bursts every
  held event in order and flips to 0-overhead direct streaming pass-through.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import time
from typing import Any, Callable, Literal

GateState = Literal["PRE_COMMIT", "COMMITTED", "ABORTED"]


@dataclass(frozen=True)
class CommitGatePolicy:
    """Explicit bounds governing when a speculative stream commits or aborts."""

    # Maximum time to hold before auto-committing (0 = immediate commit, no hold).
    max_hold_ms: float = 0.0
    # Maximum bytes held in pre-commit queue before forcing commit to protect RAM/TTFT.
    max_hold_bytes: int = 256 * 1024
    # Require explicit approve_commit() (e.g. from parallel offload classifier) before releasing.
    require_external_approval: bool = False
    # Optional health inspector called on each event while PRE_COMMIT; returning a
    # nonempty reason string immediately aborts the candidate before any byte leaks!
    health_check: Callable[[str, dict[str, Any]], str | None] | None = None
    # Auto-abort if upstream emits an Anthropic SSE error event before commit.
    abort_on_upstream_error: bool = True


@dataclass
class CommitGateStats:
    state: GateState = "PRE_COMMIT"
    held_events_peak: int = 0
    held_bytes_peak: int = 0
    held_bytes_current: int = 0
    commit_reason: str = ""
    abort_reason: str = ""
    hold_duration_ms: float = 0.0


class CommitGate:
    """Bounded, rollbackable pre-commit gate wrapping emitted SSE event streams."""

    def __init__(
        self,
        policy: CommitGatePolicy | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        on_commit: Callable[[], None] | None = None,
        on_abort: Callable[[str], None] | None = None,
    ) -> None:
        self._policy = policy or CommitGatePolicy()
        self._clock = clock
        self._on_commit = on_commit
        self._on_abort = on_abort

        self._started_at = self._clock()
        self._state: GateState = "PRE_COMMIT"
        self._external_approved = not self._policy.require_external_approval
        self._held: list[tuple[str, dict[str, Any]]] = []
        self._held_bytes = 0
        self._stats = CommitGateStats()

        # Zero-hold, no-external-approval, no-health-check fast path starts committed immediately.
        if (
            self._policy.max_hold_ms <= 0
            and not self._policy.require_external_approval
            and self._policy.health_check is None
            and not self._policy.abort_on_upstream_error
        ):
            self._transition_commit("immediate")

    @property
    def state(self) -> GateState:
        return self._state

    @property
    def is_committed(self) -> bool:
        return self._state == "COMMITTED"

    @property
    def is_aborted(self) -> bool:
        return self._state == "ABORTED"

    @property
    def stats(self) -> CommitGateStats:
        return self._stats

    def _transition_commit(self, reason: str) -> list[tuple[str, dict[str, Any]]]:
        if self._state != "PRE_COMMIT":
            return []
        self._state = "COMMITTED"
        self._stats.state = "COMMITTED"
        self._stats.commit_reason = reason
        self._stats.hold_duration_ms = max(0.0, (self._clock() - self._started_at) * 1000.0)
        burst = self._held
        self._held = []
        self._held_bytes = 0
        self._stats.held_bytes_current = 0
        if self._on_commit is not None:
            self._on_commit()
        return burst

    def approve_commit(self, reason: str = "external_approved") -> list[tuple[str, dict[str, Any]]]:
        """Grant external approval (e.g. parallel classifier confirmed tier); returns burst events."""
        if self._state != "PRE_COMMIT":
            return []
        self._external_approved = True
        return self._transition_commit(reason)

    def abort(self, reason: str = "aborted_before_commit") -> bool:
        """Discard all held events before commit so caller can seamlessly upgrade/failover.

        Returns True if aborted cleanly before any byte escaped; False if already committed.
        """
        if self._state == "COMMITTED":
            return False
        if self._state == "ABORTED":
            return True
        self._state = "ABORTED"
        self._stats.state = "ABORTED"
        self._stats.abort_reason = reason
        self._stats.hold_duration_ms = max(0.0, (self._clock() - self._started_at) * 1000.0)
        self._held.clear()
        self._held_bytes = 0
        self._stats.held_bytes_current = 0
        if self._on_abort is not None:
            self._on_abort(reason)
        return True

    def push(self, events: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
        """Feed translated SSE events into the gate; returns events ready to send to frontend."""
        if not events or self._state == "ABORTED":
            return []
        if self._state == "COMMITTED":
            return list(events)

        out: list[tuple[str, dict[str, Any]]] = []
        for ev_name, ev_obj in events:
            if self._state == "ABORTED":
                return []
            if self._state == "COMMITTED":
                out.append((ev_name, ev_obj))
                continue

            etype = ev_obj.get("type") if isinstance(ev_obj, dict) else ev_name
            if self._policy.abort_on_upstream_error and (etype == "error" or ev_name == "error"):
                msg = ""
                if isinstance(ev_obj, dict) and isinstance(ev_obj.get("error"), dict):
                    msg = str(ev_obj["error"].get("message") or "")
                self.abort(f"upstream_error: {msg}" if msg else "upstream_error")
                return []

            if self._policy.health_check is not None:
                bad_reason = self._policy.health_check(ev_name, ev_obj)
                if bad_reason:
                    self.abort(bad_reason)
                    return []

            self._held.append((ev_name, ev_obj))
            nbytes = len(json.dumps(ev_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            self._held_bytes += nbytes
            self._stats.held_bytes_current = self._held_bytes
            if len(self._held) > self._stats.held_events_peak:
                self._stats.held_events_peak = len(self._held)
            if self._held_bytes > self._stats.held_bytes_peak:
                self._stats.held_bytes_peak = self._held_bytes

            # Decide whether to commit now!
            elapsed_ms = (self._clock() - self._started_at) * 1000.0
            if self._external_approved:
                if etype == "message_stop":
                    out.extend(self._transition_commit("message_complete"))
                elif self._policy.max_hold_ms <= 0:
                    # Commit immediately on first meaningful content or tool frame!
                    if etype in ("content_block_start", "content_block_delta", "message_delta"):
                        out.extend(self._transition_commit("first_healthy_content"))
                elif elapsed_ms >= self._policy.max_hold_ms:
                    out.extend(self._transition_commit("hold_budget_elapsed"))
                elif self._held_bytes >= self._policy.max_hold_bytes:
                    out.extend(self._transition_commit("hold_bytes_reached"))
            else:
                # Waiting for external classifier; only force-commit if explicit hold timeout exceeded.
                if self._policy.max_hold_ms > 0 and elapsed_ms >= self._policy.max_hold_ms:
                    self._external_approved = True
                    out.extend(self._transition_commit("external_approval_timeout"))
                elif self._held_bytes >= self._policy.max_hold_bytes:
                    self._external_approved = True
                    out.extend(self._transition_commit("hold_bytes_reached"))

        return out

    def flush_on_eof(self) -> list[tuple[str, dict[str, Any]]]:
        """At stream EOF, commit held events ONLY if already externally approved."""
        if self._state == "PRE_COMMIT" and self._external_approved and self._held:
            return self._transition_commit("stream_eof")
        return []
