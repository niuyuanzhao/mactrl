"""Worker admission and generation-fenced release transitions."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, Literal
from uuid import uuid4

from mpcore.lease import ExclusiveLease, LeaseGrant, LeaseRejectedError
from pydantic import BaseModel, ConfigDict

AdmissionState = Literal["serving", "draining", "sealed"]


class AdmissionLease(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    lease_id: str
    route: str
    acquired_at: float


class AdmissionSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    state: AdmissionState
    active: int
    cleanup_pending: int
    owner: str | None
    generation: int
    worker_generation: str


class AdmissionBarrier:
    def __init__(self, *, max_inflight: int = 256, worker_generation: str | None = None) -> None:
        if max_inflight <= 0 or worker_generation == "":
            raise ValueError("invalid admission cap or worker generation")
        self._max_inflight = max_inflight
        self._worker_generation = worker_generation if worker_generation is not None else uuid4().hex
        self._lock = threading.Lock()
        self._rollout = ExclusiveLease()
        self._state: AdmissionState = "serving"
        self._active: set[str] = set()
        self._cleanup: set[str] = set()

    def try_enter(self, route: str) -> AdmissionLease | None:
        with self._lock:
            if self._state != "serving" or len(self._active) + len(self._cleanup) >= self._max_inflight:
                return None
            lease = AdmissionLease(lease_id=uuid4().hex, route=route, acquired_at=time.monotonic())
            self._active.add(lease.lease_id)
            return lease

    def release(self, lease_id: str, *, cleanup_pending: bool = False) -> bool:
        with self._lock:
            if lease_id not in self._active:
                return False
            self._active.remove(lease_id)
            if cleanup_pending:
                self._cleanup.add(lease_id)
            return True

    def finish_cleanup(self, lease_id: str) -> bool:
        with self._lock:
            if lease_id not in self._cleanup:
                return False
            self._cleanup.remove(lease_id)
            return True

    def begin_drain(self, owner: str) -> tuple[LeaseGrant, AdmissionSnapshot]:
        with self._lock:
            grant = self._hold_locked(owner)
            return grant, self._drain_locked(owner, grant.generation)

    def seal(self, owner: str, generation: int) -> AdmissionSnapshot:
        with self._lock:
            self._require_fence(owner, generation)
            if self._state == "serving" or self._active or self._cleanup:
                raise RuntimeError("worker is not drained")
            self._state = "sealed"
            return self._snapshot_locked()

    def resume(self, owner: str, generation: int) -> AdmissionSnapshot:
        with self._lock:
            self._require_fence(owner, generation)
            self._rollout.release(owner, generation)
            self._state = "serving"
            return self._snapshot_locked()

    def snapshot(self) -> AdmissionSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> AdmissionSnapshot:
        lease = self._rollout.snapshot()
        return AdmissionSnapshot(
            state=self._state,
            active=len(self._active),
            cleanup_pending=len(self._cleanup),
            owner=lease.holder.holder_id if lease.holder else None,
            generation=lease.generation,
            worker_generation=self._worker_generation,
        )

    def _require_fence(self, owner: str, generation: int) -> None:
        if not self._rollout.verify(owner, generation):
            raise LeaseRejectedError(409, "invalid rollout fence")

    def _hold(self, owner: str) -> LeaseGrant:
        with self._lock:
            return self._hold_locked(owner)

    def _drain_held(self, owner: str, generation: int) -> AdmissionSnapshot:
        with self._lock:
            return self._drain_locked(owner, generation)

    def _hold_locked(self, owner: str) -> LeaseGrant:
        grant, _ = self._rollout.acquire(owner, passive=True)
        return grant

    def _drain_locked(self, owner: str, generation: int) -> AdmissionSnapshot:
        self._require_fence(owner, generation)
        if self._state != "serving":
            raise RuntimeError("worker is not serving")
        self._state = "draining"
        return self._snapshot_locked()


_RELEASE_EDGES: dict[str, tuple[str, ...]] = {
    "idle": ("prepared", "holding"),
    "prepared": ("holding", "cancelled", "cancel_resuming"),
    "holding": ("draining", "sealed", "drain_failed", "rolled_back", "cancelled", "cancel_resuming"),
    "draining": ("switching", "sealed", "drain_failed", "rolled_back", "cancelled", "cancel_resuming"),
    "drain_failed": ("holding", "cancelled", "cancel_resuming"),
    "sealed": ("switching", "cancelled", "cancel_resuming"),
    "switching": ("replacing", "verified", "rolled_back", "rolling_back"),
    "replacing": ("starting", "rolling_back"),
    "starting": ("activating", "rolling_back"),
    "activating": ("completed",),
    "rolling_back": ("rollback_starting", "rollback_activating", "rollback_failed"),
    "rollback_starting": ("rollback_activating", "rollback_failed"),
    "rollback_activating": ("rolled_back", "rollback_failed"),
    "rollback_failed": ("rollback_starting", "rollback_activating", "rolled_back"),
    "cancel_resuming": ("cancel_switching", "cancelled"),
    "cancel_switching": ("cancel_activating", "cancelled"),
    "cancel_activating": ("cancelled",),
}
RELEASE_TRANSITIONS: Mapping[str, frozenset[str]] = MappingProxyType(
    {phase: frozenset(edges) for phase, edges in _RELEASE_EDGES.items()}
)
BOOTSTRAP_TRANSITIONS: Mapping[str, frozenset[str]] = MappingProxyType({
    "idle": frozenset({"prepared"}),
    "prepared": frozenset({"stopping_incumbent", "starting_frontdoor_held", "rolling_back"}),
    "stopping_incumbent": frozenset({"starting_frontdoor_held", "rolling_back"}),
    "starting_frontdoor_held": frozenset({"starting_worker", "rolling_back"}),
    "starting_worker": frozenset({"activating", "rolling_back"}),
    "activating": frozenset({"completed"}),
    "rolling_back": frozenset({"rolled_back"}),
})
RECOVERY_TRANSITIONS: Mapping[str, frozenset[str]] = MappingProxyType({
    "idle": frozenset({"prepared"}),
    "prepared": frozenset({"holding"}),
    "holding": frozenset({"switching"}),
    "switching": frozenset({"activating"}),
    "activating": frozenset({"completed"}),
})
TERMINAL_PHASES = frozenset({"completed", "cancelled", "rolled_back", "verified"})


class ReleaseStateMachine:
    """The single release phase machine: a validated transition table plus optional persistence.

    In-process callers drive a local AdmissionBarrier through ``hold``,
    ``drain``, ``switch``, ``verify`` and ``rollback``. Out-of-process
    coordinators (frontdoor plus worker) drive the same table with ``advance``
    and persist every phase through ``persist`` before acting on it.
    """

    def __init__(
        self, barrier: AdmissionBarrier | None = None, *,
        transitions: Mapping[str, frozenset[str]] = RELEASE_TRANSITIONS,
        record: Mapping[str, Any] | None = None, persist: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._barrier = barrier
        self._transitions = transitions
        self._persist = persist
        self._lock = threading.Lock()
        self._record: dict[str, Any] = dict(record) if record else {"phase": "idle"}
        phase = self._record.get("phase")
        if phase not in transitions and phase not in TERMINAL_PHASES:
            raise ValueError("release record has an unknown phase")
        self._target: str | None = None

    @property
    def state(self) -> str:
        with self._lock:
            return self._record["phase"]

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_PHASES

    @property
    def record(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._record)

    def advance(self, phase: str, **fields: Any) -> dict[str, Any]:
        """Validate and persist a transition (or a same-phase field update); return the new record."""
        with self._lock:
            current = self._record["phase"]
            if phase != current and phase not in self._transitions.get(current, frozenset()):
                raise RuntimeError(f"release cannot transition from {current} to {phase}")
            updated = {**self._record, **fields, "phase": phase}
            if self._persist is not None:
                self._persist(dict(updated))
            self._record = updated
            return dict(updated)

    def hold(self, owner: str, target_worker_generation: str) -> LeaseGrant:
        barrier = self._local()
        with self._lock:
            self._require_phase("idle")
            if not target_worker_generation or target_worker_generation == barrier.snapshot().worker_generation:
                raise ValueError("target must identify a new worker generation")
            grant = barrier._hold(owner)
            self._target = target_worker_generation
            self._move_locked("holding")
            return grant

    def drain(self, owner: str, generation: int) -> AdmissionSnapshot:
        barrier = self._local()
        with self._lock:
            self._require_phase("holding")
            snapshot = barrier._drain_held(owner, generation)
            self._move_locked("draining")
            return snapshot

    def switch(self, owner: str, generation: int) -> AdmissionSnapshot:
        barrier = self._local()
        with self._lock:
            self._require_phase("draining")
            snapshot = barrier.seal(owner, generation)
            self._move_locked("switching")
            return snapshot

    def verify(self, owner: str, generation: int, observed_worker_generation: str) -> AdmissionSnapshot:
        barrier = self._local()
        with self._lock:
            self._require_phase("switching")
            if observed_worker_generation != self._target:
                raise RuntimeError("observed worker generation does not match target")
            snapshot = barrier.seal(owner, generation)
            self._move_locked("verified")
            return snapshot

    def rollback(self, owner: str, generation: int) -> AdmissionSnapshot:
        barrier = self._local()
        with self._lock:
            self._require_phase("holding", "draining", "switching")
            snapshot = barrier.resume(owner, generation)
            self._move_locked("rolled_back")
            return snapshot

    def _local(self) -> AdmissionBarrier:
        if self._barrier is None:
            raise RuntimeError("this release machine has no local admission barrier")
        return self._barrier

    def _move_locked(self, phase: str) -> None:
        current = self._record["phase"]
        if phase not in self._transitions.get(current, frozenset()):
            raise RuntimeError(f"release cannot transition from {current} to {phase}")
        updated = {**self._record, "phase": phase}
        if self._persist is not None:
            self._persist(dict(updated))
        self._record = updated

    def _require_phase(self, *allowed: str) -> None:
        if self._record["phase"] not in allowed:
            raise RuntimeError(f"release cannot transition from {self._record['phase']}")
