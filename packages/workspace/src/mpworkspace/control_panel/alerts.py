"""Durable condition alerts: debounce, acknowledgement, retention and reminder deadlines."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import math
from pathlib import Path
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from mpcore.resource import CasConflictError, ResourceSpec, ResourceStore

Severity = Literal["critical", "warning"]
AlertSink = Callable[..., None]
_HISTORY_CAP = 200
_HISTORY_AGE_S = 14 * 86400
_CONFIRM_POLLS = 2
_REMINDER_DELAYS_S = (3600, 7200, 14400, 28800, 43200)


class PanelAction(BaseModel):
    model_config = ConfigDict(frozen=True)
    kind: Literal["panel"] = "panel"
    tab: str
    label: str


class AlertCondition(BaseModel):
    """The current probe evidence and its raise policy; operator state belongs to the center."""

    model_config = ConfigDict(frozen=True)
    id: str
    source: str
    severity: Severity
    title: str
    detail: str
    action: PanelAction | None = None
    confirm_polls: int = Field(default=_CONFIRM_POLLS, ge=1, exclude=True)
    dwell_s: FiniteFloat = Field(default=0.0, ge=0, exclude=True)
    # Conditions that describe a change worth hearing both ways also announce when they observably clear.
    recovery_title: str | None = Field(default=None, exclude=True)
    recovery_detail: str | None = Field(default=None, exclude=True)


class Alert(AlertCondition):
    since: FiniteFloat
    last_seen: FiniteFloat
    resolved_at: FiniteFloat | None = None
    acked_at: FiniteFloat | None = None


class _ActiveAlert(BaseModel):
    alert: Alert
    next_reminder: FiniteFloat | None = None
    reminder_index: int = Field(default=0, ge=0, lt=len(_REMINDER_DELAYS_S))


class _Recovery(BaseModel):
    """What to announce when a present condition (active or baseline) is observed clear."""

    source: str
    severity: Severity
    title: str
    detail: str
    action: PanelAction | None = None


class _StoredState(BaseModel):
    active: dict[str, _ActiveAlert] = Field(default_factory=dict)
    history: list[Alert] = Field(default_factory=list)
    observed: dict[str, int] = Field(default_factory=dict)
    baseline: list[str] = Field(default_factory=list)
    clearing: list[str] = Field(default_factory=list)
    recovery: dict[str, _Recovery] = Field(default_factory=dict)


@dataclass(frozen=True)
class AlertPoll:
    """One sample, with observed scopes, unknown exceptions, and inventory prefixes.

    Observed scopes provide evidence to initialize or raise. Inventory prefixes only clear
    conditions and retire scopes no longer listed, without initializing new scopes.
    """

    conditions: tuple[AlertCondition, ...] = ()
    unobserved: tuple[str, ...] = ()
    observed: tuple[str, ...] = ()
    inventories: tuple[str, ...] = ()


def _retain(history: list[Alert], now: float) -> list[Alert]:
    return [alert for alert in history
            if alert.resolved_at is not None and now - alert.resolved_at < _HISTORY_AGE_S][:_HISTORY_CAP]


class AlertCenter:
    """Serialize polls and acknowledgements, publishing only committed snapshots."""

    def __init__(self, state_file: Path, *, clock: Callable[[], float] = time.time) -> None:
        self._store = ResourceStore(ResourceSpec(
            state_file, "json", schema=_StoredState, optional=True, default_factory=_StoredState, file_mode=0o600,
        ))
        self._clock = clock
        self._lock = asyncio.Lock()
        self._state: _StoredState | None = None
        self._rev = ""
        # Consecutive observations not yet committed: (count, first observation time).
        self._streaks: dict[str, tuple[int, float]] = {}

    async def _load(self) -> _StoredState:
        if self._state is None:
            revision = await asyncio.to_thread(self._store.read)
            self._rev, self._state = revision.rev, revision.value
        return self._state

    async def _commit(self, state: _StoredState) -> None:
        if state == self._state:
            return
        # Cancelled request/poll waiters must not let a second writer pass until the CAS settles.
        task = asyncio.create_task(asyncio.to_thread(self._store.save, state, expected_rev=self._rev))
        try:
            try:
                revision = await asyncio.shield(task)
            except asyncio.CancelledError:
                revision = await task
                self._rev, self._state = revision.rev, revision.value
                raise
        except CasConflictError:
            self._state = None
            self._streaks.clear()
            raise
        self._rev, self._state = revision.rev, revision.value

    async def snapshot(self) -> dict:
        """Return active/history/counts and a wall-clock generation timestamp without probing."""
        async with self._lock:
            state = await self._load()
            now = self._clock()
            active = sorted((entry.alert for entry in state.active.values()),
                            key=lambda alert: (alert.severity != "critical", -alert.since, alert.id))
            return {
                "active": [alert.model_dump() for alert in active],
                "history": [alert.model_dump() for alert in _retain(state.history, now)],
                "counts": {level: sum(alert.severity == level for alert in active)
                           for level in ("critical", "warning")},
                "generated_at": now,
            }

    async def observe(self, poll: AlertPoll) -> list[Alert]:
        """Commit one observation and return initial alerts or reminders due for delivery."""
        async with self._lock:
            state = await self._load()
            now = self._clock()
            active, history = dict(state.active), list(state.history)
            ready = {scope for scope, count in state.observed.items() if count >= _CONFIRM_POLLS}
            scopes = sorted({scope for scope in poll.observed if not scope.startswith(poll.unobserved)},
                            key=len, reverse=True)
            observed = dict.fromkeys(ready, _CONFIRM_POLLS)
            observed.update((scope, min(_CONFIRM_POLLS, state.observed.get(scope, 0) + 1)) for scope in scopes)
            for scope in observed.keys() - set(scopes):
                if scope.startswith(poll.inventories) and not scope.startswith(poll.unobserved):
                    del observed[scope]
            baseline = set(state.baseline)
            previous_clearing = set(state.clearing)
            clearing: set[str] = set()
            streaks: dict[str, tuple[int, float]] = {}
            pushes: list[Alert] = []
            present = {condition.id: condition for condition in poll.conditions}
            recovery = dict(state.recovery)
            for key, condition in present.items():
                if condition.recovery_title is not None and condition.recovery_detail is not None:
                    recovery[key] = _Recovery(source=condition.source, severity=condition.severity,
                                              title=condition.recovery_title, detail=condition.recovery_detail,
                                              action=condition.action)
                entry = active.get(key)
                if entry is None:
                    scope = next((scope for scope in scopes if key.startswith(scope)), None)
                    # Before two known observations there is no confirmed clear state to transition from.
                    if scope not in ready or key in baseline:
                        baseline.add(key)
                        continue
                    count, first = self._streaks.get(key, (0, now))
                    count += 1
                    if count < condition.confirm_polls or now - first < condition.dwell_s:
                        streaks[key] = (count, first)
                        continue
                    # Keep the occurrence stamp distinct even after a wall-clock rollback.
                    previous = max((alert.since for alert in history if alert.id == key), default=-math.inf)
                    since = max(now, math.nextafter(previous, math.inf))
                    alert = Alert(**condition.model_dump(), since=since, last_seen=now)
                    next_reminder = now + _REMINDER_DELAYS_S[0] if alert.severity == "critical" else None
                    active[key] = _ActiveAlert(alert=alert, next_reminder=next_reminder)
                    pushes.append(alert)
                    continue
                alert = Alert(**condition.model_dump(), since=entry.alert.since, last_seen=now,
                              acked_at=entry.alert.acked_at)
                if alert.severity != entry.alert.severity:
                    # A stable occurrence can change severity without losing its acknowledgment.
                    deadline = now + _REMINDER_DELAYS_S[0] if alert.severity == "critical" else None
                    active[key] = _ActiveAlert(alert=alert, next_reminder=deadline)
                else:
                    active[key] = entry.model_copy(update={"alert": alert})
            for key in sorted((active.keys() | baseline) - present.keys()):
                if not key.startswith(poll.observed + poll.inventories) or key.startswith(poll.unobserved):
                    continue
                if key not in previous_clearing:
                    clearing.add(key)
                    continue
                was_baseline = key in baseline
                if was_baseline:
                    baseline.remove(key)
                else:
                    history.insert(0, active.pop(key).alert.model_copy(update={"resolved_at": now}))
                notice = recovery.pop(key, None)
                # A key retired with its scope (e.g. a candidate removed from the routes) did not come back.
                if notice is not None and any(key.startswith(scope) for scope in scopes):
                    back = Alert(id=key, since=now, last_seen=now, resolved_at=now, **notice.model_dump())
                    if was_baseline:
                        # A baseline condition never had an entry of its own, so the return is its only record.
                        history.insert(0, back)
                    pushes.append(back)
            for key, entry in active.items():
                alert, deadline = entry.alert, entry.next_reminder
                # An alert observed clear is awaiting confirmation, so it is not reminded meanwhile.
                if key in clearing or deadline is None or now < deadline:
                    continue
                if alert.severity == "critical" and alert.acked_at is None:
                    pushes.append(alert)
                    index = min(entry.reminder_index + 1, len(_REMINDER_DELAYS_S) - 1)
                    active[key] = entry.model_copy(update={
                        "next_reminder": now + _REMINDER_DELAYS_S[index], "reminder_index": index,
                    })
            recovery = {key: notice for key, notice in recovery.items() if key in active or key in baseline}
            await self._commit(_StoredState(active=active, history=_retain(history, now), observed=observed,
                                            baseline=sorted(baseline), clearing=sorted(clearing), recovery=recovery))
            self._streaks = streaks
            return pushes

    async def ack(self, key: str, since: float) -> bool:
        """Acknowledge only the matching active occurrence; return False for a stale card."""
        async with self._lock:
            state = await self._load()
            entry = state.active.get(key)
            if entry is None or entry.alert.since != since:
                return False
            if entry.alert.acked_at is None:
                alert = entry.alert.model_copy(update={"acked_at": self._clock()})
                active = {**state.active, key: _ActiveAlert(alert=alert)}
                await self._commit(state.model_copy(update={"active": active}))
            return True
