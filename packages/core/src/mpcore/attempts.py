"""Attempt graph executor with irreversible commit fences and scoped cooldown ledgers."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, model_validator

Disposition = Literal[
    "retry_same",
    "next_candidate",
    "fallback",
    "terminal_error",
    "policy_refusal",
]
AttemptStatus = Literal[
    "succeeded",
    "failed",
    "skipped_cooldown",
    "aborted_after_commit",
]


_LOGGER = logging.getLogger(__name__)


def _check_finite_number(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _check_finite_nonneg(value: float, name: str) -> float:
    result = _check_finite_number(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be nonnegative")
    return result


def _check_nonempty_str(value: str, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _check_strict_int(value: int, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an int >= {minimum}")
    return value


class BreakerStatus(BaseModel):
    """Point-in-time admission verdict for one scoped cooldown/breaker entry."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    retry_at: float | None = None
    reason: str | None = None
    latched: bool = False


class CooldownPolicy(BaseModel):
    """Failure cooldown and optional operator-latched breaker thresholds."""

    model_config = ConfigDict(frozen=True)

    failure_ttl_seconds: StrictFloat | StrictInt
    latch_after_failures: StrictInt | None = None
    max_ttl_seconds: StrictFloat | StrictInt = 3600.0

    @model_validator(mode="after")
    def _validate_policy(self) -> CooldownPolicy:
        _check_finite_nonneg(self.failure_ttl_seconds, "failure_ttl_seconds")
        _check_finite_nonneg(self.max_ttl_seconds, "max_ttl_seconds")
        if self.latch_after_failures is not None:
            _check_strict_int(self.latch_after_failures, "latch_after_failures", minimum=1)
        return self


_MAX_CAPPED_DEADLINES = 64


@dataclass
class _LedgerEntry:
    generation: int
    retry_at: float | None = None
    reason: str | None = None
    latched: bool = False
    failures: int = 0
    capped_deadlines: dict[float, float] | None = None


class CooldownLedger:
    """Bounded cooldown and latched breaker state with fenced attempt writes."""

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, max_entries: int = 4096
    ) -> None:
        self._clock = clock
        self._max_entries = _check_strict_int(max_entries, "max_entries", minimum=1)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], _LedgerEntry] = {}
        self._cleared_fences: dict[tuple[str, str], int] = {}
        self._last_now = -math.inf
        self._generation = 0
        self._absent_generation = 0

    def _now_locked(self) -> float:
        self._last_now = max(self._last_now, _check_finite_number(self._clock(), "clock()"))
        return self._last_now

    def _advance_generation_locked(self) -> int:
        self._generation += 1
        return self._generation

    def _prune_for_insert_locked(self, now: float) -> None:
        if len(self._entries) < self._max_entries:
            return
        expired = [
            key for key, entry in self._entries.items()
            if not entry.latched
            and (entry.retry_at is None or entry.retry_at <= now)
            and not any(raw > now for raw in (entry.capped_deadlines or ()))
        ]
        if not expired:
            raise RuntimeError("cooldown ledger capacity exhausted")
        for key in expired:
            del self._entries[key]
        # Without unbounded per-key tombstones, rotate all absent-key permits on eviction.
        self._absent_generation = self._advance_generation_locked()

    def _current_generation(
        self, scoped_key: tuple[str, str], entry: _LedgerEntry | None, generation: int | None
    ) -> int:
        if entry is not None:
            current = entry.generation
        else:
            current = max(self._absent_generation, self._cleared_fences.get(scoped_key, 0))
        if generation is not None and generation > current:
            raise ValueError("generation exceeds current ledger generation")
        return current

    def _absolute_deadline_locked(
        self, entry: _LedgerEntry, now: float, raw: float, policy: CooldownPolicy | None
    ) -> float:
        if raw <= now:
            return raw
        if entry.capped_deadlines is not None:
            entry.capped_deadlines = {raw: cap for raw, cap in entry.capped_deadlines.items() if raw > now}
            if raw in entry.capped_deadlines:
                return entry.capped_deadlines[raw]
        deadline = min(raw, now + policy.max_ttl_seconds) if policy is not None else raw
        if deadline < raw:
            if entry.capped_deadlines is None:
                entry.capped_deadlines = {}
            if len(entry.capped_deadlines) >= _MAX_CAPPED_DEADLINES:
                raise RuntimeError("capped retry deadline history exhausted for scoped key")
            entry.capped_deadlines[raw] = deadline
        return deadline

    def _status_for(self, entry: _LedgerEntry | None, now: float) -> BreakerStatus:
        if entry is None:
            return BreakerStatus(allowed=True, retry_at=None, reason=None, latched=False)
        if entry.latched:
            return BreakerStatus(
                allowed=False,
                retry_at=entry.retry_at,
                reason=entry.reason,
                latched=True,
            )
        if entry.retry_at is not None and now < entry.retry_at:
            return BreakerStatus(
                allowed=False,
                retry_at=entry.retry_at,
                reason=entry.reason,
                latched=False,
            )
        return BreakerStatus(allowed=True, retry_at=None, reason=None, latched=False)

    def _snapshot_entry(self, entry: _LedgerEntry, now: float) -> dict[str, Any]:
        status = self._status_for(entry, now)
        remaining = 0.0
        if entry.retry_at is not None and now < entry.retry_at:
            remaining = entry.retry_at - now
        return {
            "allowed": status.allowed,
            "retry_at": status.retry_at,
            "reason": status.reason,
            "latched": status.latched,
            "failures": entry.failures,
            "generation": entry.generation,
            "remaining_seconds": remaining,
        }

    def admit(self, scope: str, key: str) -> tuple[BreakerStatus, int]:
        """Observe admission and its completion fence in the same lock acquisition."""
        _check_nonempty_str(scope, "scope")
        _check_nonempty_str(key, "key")
        with self._lock:
            scoped_key = (scope, key)
            entry = self._entries.get(scoped_key)
            return self._status_for(entry, self._now_locked()), self._current_generation(scoped_key, entry, None)

    def check(self, scope: str, key: str) -> BreakerStatus:
        return self.admit(scope, key)[0]

    def observe(
        self,
        scope: str,
        key: str,
        *,
        now: float | None = None,
    ) -> tuple[BreakerStatus, float]:
        """Purely observe scoped status at a monotonic high-water timestamp without mutating ledger state."""
        _check_nonempty_str(scope, "scope")
        _check_nonempty_str(key, "key")
        supplied = _check_finite_number(now, "now") if now is not None else None
        with self._lock:
            raw = supplied if supplied is not None else _check_finite_number(self._clock(), "clock()")
            effective = max(self._last_now, raw)
            entry = self._entries.get((scope, key))
            return self._status_for(entry, effective), effective

    def generation_of(self, scope: str, key: str) -> int:
        return self.admit(scope, key)[1]

    def record_failure(
        self,
        scope: str,
        key: str,
        *,
        reason: str,
        ttl_seconds: float | None = None,
        retry_at: float | None = None,
        policy: CooldownPolicy | None = None,
        generation: int | None = None,
    ) -> BreakerStatus:
        _check_nonempty_str(scope, "scope")
        _check_nonempty_str(key, "key")
        _check_nonempty_str(reason, "reason")
        if ttl_seconds is not None:
            ttl_seconds = _check_finite_nonneg(ttl_seconds, "ttl_seconds")
        if retry_at is not None:
            retry_at = _check_finite_nonneg(retry_at, "retry_at")
        if generation is not None:
            _check_strict_int(generation, "generation")
        if ttl_seconds is None and retry_at is None and policy is None:
            raise ValueError("must provide ttl_seconds, retry_at, or policy")

        with self._lock:
            now = self._now_locked()
            scoped_key = (scope, key)
            entry = self._entries.get(scoped_key)
            current_gen = self._current_generation(scoped_key, entry, generation)
            if generation is not None and generation < current_gen:
                return self._status_for(entry, now)

            deadlines: list[float] = []
            if ttl_seconds is None and retry_at is None and policy is not None:
                ttl_seconds = policy.failure_ttl_seconds
            if ttl_seconds is not None:
                capped = min(ttl_seconds, policy.max_ttl_seconds) if policy is not None else ttl_seconds
                deadlines.append(_check_finite_number(now + capped, "cooldown deadline"))
            new_entry = entry is None
            if entry is None:
                entry = _LedgerEntry(generation=current_gen)
            if retry_at is not None:
                deadlines.append(self._absolute_deadline_locked(entry, now, retry_at, policy))
            if new_entry:
                self._prune_for_insert_locked(now)
                self._entries[scoped_key] = entry
                self._cleared_fences.pop(scoped_key, None)

            entry.failures += 1
            candidate_retry_at = max(deadlines) if deadlines else None
            if candidate_retry_at is not None and candidate_retry_at > now:
                if entry.retry_at is None or candidate_retry_at >= entry.retry_at:
                    entry.retry_at = candidate_retry_at
                    if not entry.latched:
                        entry.reason = reason
            elif entry.reason is None and not entry.latched:
                entry.reason = reason

            if (
                policy is not None
                and policy.latch_after_failures is not None
                and entry.failures >= policy.latch_after_failures
            ):
                if not entry.latched:
                    entry.latched = True
                    entry.reason = reason

            return self._status_for(entry, now)

    def record_success(
        self,
        scope: str,
        key: str,
        *,
        generation: int | None = None,
    ) -> None:
        _check_nonempty_str(scope, "scope")
        _check_nonempty_str(key, "key")
        if generation is not None:
            _check_strict_int(generation, "generation")

        with self._lock:
            self._now_locked()
            scoped_key = (scope, key)
            entry = self._entries.get(scoped_key)
            current_gen = self._current_generation(scoped_key, entry, generation)
            if generation is not None and generation < current_gen:
                return
            if entry is None or entry.latched:
                return
            entry.failures = 0
            entry.retry_at = None
            entry.reason = None

    def clear(self, scope: str, key: str) -> bool:
        _check_nonempty_str(scope, "scope")
        _check_nonempty_str(key, "key")
        with self._lock:
            now = self._now_locked()
            scoped_key = (scope, key)
            entry = self._entries.get(scoped_key)
            if entry is None:
                # Fence only this absent (scope, key) without invalidating unrelated keys.
                new_gen = self._advance_generation_locked()
                self._cleared_fences.pop(scoped_key, None)
                if len(self._cleared_fences) >= self._max_entries:
                    oldest_key = next(iter(self._cleared_fences))
                    del self._cleared_fences[oldest_key]
                self._cleared_fences[scoped_key] = new_gen
                return False
            had_state = entry.failures > 0 or not self._status_for(entry, now).allowed
            self._entries[scoped_key] = _LedgerEntry(generation=self._advance_generation_locked())
            self._cleared_fences.pop(scoped_key, None)
            return had_state

    def snapshot(self, scope: str | None = None) -> dict[str, dict[str, Any]]:
        if scope is not None:
            _check_nonempty_str(scope, "scope")
        with self._lock:
            now = self._now_locked()
            if scope is not None:
                return {
                    key: self._snapshot_entry(entry, now)
                    for (entry_scope, key), entry in self._entries.items()
                    if entry_scope == scope
                }
            grouped: dict[str, dict[str, Any]] = {}
            for (entry_scope, key), entry in self._entries.items():
                grouped.setdefault(entry_scope, {})[key] = self._snapshot_entry(entry, now)
            return grouped


class AttemptDecision(BaseModel):
    """Typed transition directive returned by an attempt error classifier."""

    model_config = ConfigDict(frozen=True)

    disposition: Disposition
    reason: str
    retry_after: StrictFloat | StrictInt | None = None
    cooldown_ttl: StrictFloat | StrictInt | None = None
    record_cooldown: bool = False
    cooldown_policy: CooldownPolicy | None = None

    @model_validator(mode="after")
    def _validate_decision(self) -> AttemptDecision:
        _check_nonempty_str(self.reason, "reason")
        if self.retry_after is not None:
            _check_finite_nonneg(self.retry_after, "retry_after")
        if self.cooldown_ttl is not None:
            _check_finite_nonneg(self.cooldown_ttl, "cooldown_ttl")
        return self


class AttemptContext:
    """Per-attempt execution context enforcing irreversible first-content commits."""

    def __init__(
        self,
        *,
        candidate_id: str,
        attempt_no: int,
        deadline_at: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._candidate_id = _check_nonempty_str(candidate_id, "candidate_id")
        self._attempt_no = _check_strict_int(attempt_no, "attempt_no", minimum=1)
        self._deadline_at = deadline_at
        self._clock = clock
        self._committed = False

    @property
    def candidate_id(self) -> str:
        return self._candidate_id

    @property
    def attempt_no(self) -> int:
        return self._attempt_no

    @property
    def committed(self) -> bool:
        return self._committed

    def commit(self) -> None:
        self._committed = True

    def remaining_seconds(self) -> float:
        if self._deadline_at is None:
            return math.inf
        return max(0.0, self._deadline_at - _check_finite_number(self._clock(), "clock()"))


@dataclass(frozen=True)
class AttemptCandidate:
    """Declarative candidate node inside an attempt graph."""

    id: str
    scope: str
    execute: Callable[[AttemptContext], Awaitable[Any]]
    max_retries: int = 0
    is_fallback: bool = False

    def __post_init__(self) -> None:
        _check_nonempty_str(self.id, "id")
        _check_nonempty_str(self.scope, "scope")
        _check_strict_int(self.max_retries, "max_retries", minimum=0)
        if not callable(self.execute):
            raise ValueError("execute must be callable")


class AttemptRecord(BaseModel):
    """Observation record for one candidate skip or attempt execution."""

    model_config = ConfigDict(frozen=True)

    candidate_id: str
    attempt_no: int
    status: AttemptStatus
    reason: str | None = None
    committed: bool = False
    duration_ms: float = 0.0


class AttemptOutcome(BaseModel):
    """Terminal result of running an attempt graph."""

    model_config = ConfigDict(frozen=True)

    ok: bool
    value: Any = None
    committed: bool = False
    terminal_reason: str | None = None
    winning_candidate: str | None = None
    records: list[AttemptRecord] = Field(default_factory=list)


def _record_decision_cooldown(
    ledger: CooldownLedger | None,
    candidate: AttemptCandidate,
    decision: AttemptDecision,
    generation: int,
) -> BreakerStatus | None:
    if ledger is None or not decision.record_cooldown or decision.disposition == "policy_refusal":
        return None
    ttl = decision.cooldown_ttl if decision.cooldown_ttl is not None else decision.retry_after
    if ttl is None and decision.cooldown_policy is None:
        raise ValueError("record_cooldown=True requires cooldown_ttl, retry_after, or cooldown_policy")
    return ledger.record_failure(
        candidate.scope,
        candidate.id,
        reason=decision.reason,
        ttl_seconds=ttl,
        policy=decision.cooldown_policy,
        generation=generation,
    )


class _DeadlineExceeded(Exception):
    """The executor's budget expired, not an upstream TimeoutError."""


async def _await_with_budget(awaitable: Awaitable[Any], remaining: float) -> Any:
    if math.isinf(remaining):
        return await awaitable

    operation_timeout: TimeoutError | None = None

    async def run() -> Any:
        nonlocal operation_timeout
        try:
            return await awaitable
        except TimeoutError as exc:
            operation_timeout = exc
            raise

    try:
        return await asyncio.wait_for(run(), timeout=remaining)
    except TimeoutError as exc:
        if exc is operation_timeout:
            raise
        raise _DeadlineExceeded from exc


class AttemptExecutor:
    """Executes ordered primary and fallback candidates under commit and deadline fences."""

    async def execute(
        self,
        candidates: Sequence[AttemptCandidate],
        *,
        classify_error: Callable[[Exception, AttemptCandidate, AttemptContext], AttemptDecision],
        ledger: CooldownLedger | None = None,
        deadline_seconds: float | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> AttemptOutcome:
        if deadline_seconds is not None:
            deadline_seconds = _check_finite_nonneg(deadline_seconds, "deadline_seconds")
        if not candidates:
            return AttemptOutcome(ok=False, terminal_reason="no_candidates", records=[])

        deadline_at = (
            _check_finite_number(_check_finite_number(clock(), "clock()") + deadline_seconds, "deadline_at")
            if deadline_seconds is not None
            else None
        )
        primaries = [cand for cand in candidates if not cand.is_fallback]
        fallbacks = [cand for cand in candidates if cand.is_fallback]

        records: list[AttemptRecord] = []
        last_reason: str | None = None
        saw_deadline = False

        def deadline_outcome() -> AttemptOutcome:
            return AttemptOutcome(ok=False, terminal_reason="deadline_exceeded", records=records)

        for phase in (primaries, fallbacks):
            jump_to_fallback = False
            for cand in phase:
                for attempt_no in range(1, cand.max_retries + 2):
                    if deadline_at is not None and clock() >= deadline_at:
                        return deadline_outcome()
                    gen = 0
                    if ledger is not None:
                        status, gen = ledger.admit(cand.scope, cand.id)
                        if not status.allowed:
                            records.append(
                                AttemptRecord(
                                    candidate_id=cand.id,
                                    attempt_no=0 if attempt_no == 1 else attempt_no,
                                    status="skipped_cooldown",
                                    reason=status.reason or ("latched" if status.latched else "cooldown"),
                                )
                            )
                            break

                    ctx = AttemptContext(
                        candidate_id=cand.id, attempt_no=attempt_no, deadline_at=deadline_at, clock=clock
                    )
                    started = clock()
                    remaining = ctx.remaining_seconds()
                    if remaining <= 0.0:
                        return deadline_outcome()
                    try:
                        value = await _await_with_budget(cand.execute(ctx), remaining)
                        if not ctx.committed and ctx.remaining_seconds() <= 0.0:
                            raise _DeadlineExceeded
                    except Exception as exc:
                        elapsed_ms = max(0.0, (clock() - started) * 1000.0)
                        timed_out = isinstance(exc, _DeadlineExceeded)
                        if timed_out or ctx.committed:
                            reason = "deadline_exceeded" if timed_out else "aborted_after_commit"
                            if not timed_out:
                                try:
                                    decision = classify_error(exc, cand, ctx)
                                    reason = _check_nonempty_str(decision.reason, "reason")
                                    _record_decision_cooldown(ledger, cand, decision, gen)
                                except Exception as bookkeeping_error:
                                    _LOGGER.warning(
                                        "Post-commit classification or cooldown failed (%s)",
                                        type(bookkeeping_error).__name__,
                                    )
                            records.append(
                                AttemptRecord(
                                    candidate_id=cand.id,
                                    attempt_no=attempt_no,
                                    status="aborted_after_commit" if ctx.committed else "failed",
                                    reason=reason,
                                    committed=ctx.committed,
                                    duration_ms=elapsed_ms,
                                )
                            )
                            return AttemptOutcome(
                                ok=False, committed=ctx.committed, terminal_reason=reason, records=records
                            )

                        decision = classify_error(exc, cand, ctx)
                        last_reason = decision.reason
                        records.append(
                            AttemptRecord(
                                candidate_id=cand.id,
                                attempt_no=attempt_no,
                                status="failed",
                                reason=decision.reason,
                                duration_ms=elapsed_ms,
                            )
                        )
                        cooldown = _record_decision_cooldown(ledger, cand, decision, gen)
                        if decision.disposition in ("policy_refusal", "terminal_error"):
                            return AttemptOutcome(ok=False, terminal_reason=decision.reason, records=records)
                        if decision.disposition == "fallback":
                            jump_to_fallback = phase is primaries
                            break
                        if decision.disposition == "next_candidate" or attempt_no > cand.max_retries:
                            break
                        if cooldown is not None and not cooldown.allowed:
                            break

                        wait_s = decision.retry_after if decision.retry_after is not None else 0.0
                        remaining = ctx.remaining_seconds()
                        if remaining <= 0.0:
                            return deadline_outcome()
                        if wait_s >= remaining:
                            saw_deadline = True
                            break
                        if wait_s > 0.0:
                            try:
                                await _await_with_budget(sleep_fn(wait_s), remaining)
                            except _DeadlineExceeded:
                                return deadline_outcome()
                    else:
                        if ledger is not None:
                            ledger.record_success(cand.scope, cand.id, generation=gen)
                        records.append(
                            AttemptRecord(
                                candidate_id=cand.id,
                                attempt_no=attempt_no,
                                status="succeeded",
                                committed=ctx.committed,
                                duration_ms=max(0.0, (clock() - started) * 1000.0),
                            )
                        )
                        return AttemptOutcome(
                            ok=True,
                            value=value,
                            committed=ctx.committed,
                            winning_candidate=cand.id,
                            records=records,
                        )

                if jump_to_fallback:
                    break

        if saw_deadline:
            terminal = "deadline_exceeded"
        elif last_reason is not None:
            terminal = last_reason
        elif records and all(r.status == "skipped_cooldown" for r in records):
            terminal = "all_candidates_cooling"
        else:
            terminal = "exhausted"
        return AttemptOutcome(
            ok=False,
            committed=False,
            terminal_reason=terminal,
            records=records,
        )
