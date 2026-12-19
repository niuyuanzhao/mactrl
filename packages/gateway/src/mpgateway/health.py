"""Persisted candidate health: cooldown ladders, channel breakers, and manual clears.

The state file keeps one record per candidate key (species safe-name) plus three meta
keys (``__schema__``, ``__retired__``, ``__channel_breakers__``) and survives restarts.
Mutations update an in-memory snapshot under a lock; persistence is coalesced by a
background writer thread when started, and written synchronously otherwise.

Ladders (by failure category):

- ``soft``: fixed ``soft_cooldown`` seconds.
- ``quota``: the upstream reset time clamped to ``[quota_min, quota_max]``; an exact CPA
  ``model_cooldown`` is honoured with a 5 s floor; an unexplained antigravity quota error
  probes at ``quota_min`` then ``2*quota_min`` before trusting the reset time; without any
  reset time the base cooldown doubles per failure (capped at 6 steps). A disabled
  account (Terms of Service) cools for ``tos_cooldown`` and, on the antigravity channel,
  latches a channel breaker over every antigravity candidate until a manual clear.
- ``rate``: a first unexplained rejection probes for ``rate_probe`` seconds, then the
  fixed ``rate_cooldown``; an upstream reset time is honoured.
- ``hard``: the base cooldown doubles per consecutive failure, capped at one hour.
"""

from __future__ import annotations

import copy
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agy_safety_sentinel import GUARDED_CHANNEL
from .failures import UpstreamFailure
from .state import CoalescingJsonWriter, read_json_document

SCHEMA_KEY = "__schema__"
RETIRED_KEY = "__retired__"
CHANNEL_BREAKERS_KEY = "__channel_breakers__"
META_KEYS = (SCHEMA_KEY, RETIRED_KEY, CHANNEL_BREAKERS_KEY)
SCHEMA_VERSION = 2
_LOGGER = logging.getLogger(__name__)


def _env_int(environ: Mapping[str, str], keys: tuple[str, ...], default: int) -> int:
    for key in keys:
        raw = environ.get(key)
        if raw is not None and str(raw).strip():
            try:
                return int(str(raw).strip())
            except ValueError:
                pass
    return default


@dataclass(frozen=True)
class CooldownSettings:
    """Cooldown ladder constants (seconds); defaults match the operator's deployed values."""

    base_cooldown: int = 300
    soft_cooldown: int = 60
    rate_cooldown: int = 30
    rate_probe: int = 5
    quota_min: int = 60
    quota_max: int = 6 * 3600
    tos_cooldown: int = 6 * 3600
    cpa_cooldown_min: int = 5
    hard_max: int = 3600

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> CooldownSettings:
        """Build cooldown settings from ``MPGATEWAY_*`` env vars with legacy ``UNICLAUDE_*`` fallbacks."""
        env = os.environ if environ is None else environ
        return cls(
            base_cooldown=max(0, _env_int(env, ("MPGATEWAY_ROUTE_COOLDOWN_SECONDS", "UNICLAUDE_ROUTE_COOLDOWN_SECONDS"), 300)),
            soft_cooldown=max(0, _env_int(env, ("MPGATEWAY_ROUTE_SOFT_COOLDOWN_SECONDS", "UNICLAUDE_ROUTE_SOFT_COOLDOWN_SECONDS"), 60)),
            rate_cooldown=max(0, _env_int(env, ("MPGATEWAY_ROUTE_RATE_COOLDOWN_SECONDS", "UNICLAUDE_ROUTE_RATE_COOLDOWN_SECONDS"), 30)),
            rate_probe=max(0, _env_int(env, ("MPGATEWAY_ROUTE_RATE_PROBE_COOLDOWN_SECONDS", "UNICLAUDE_ROUTE_RATE_PROBE_COOLDOWN_SECONDS"), 5)),
            quota_min=max(1, _env_int(env, (
                "MPGATEWAY_ROUTE_QUOTA_COOLDOWN_MIN_SECONDS", "MPGATEWAY_ROUTE_QUOTA_COOLDOWN_MIN",
                "UNICLAUDE_ROUTE_QUOTA_COOLDOWN_MIN_SECONDS", "UNICLAUDE_ROUTE_QUOTA_COOLDOWN_MIN",
            ), 60)),
            quota_max=max(60, _env_int(env, (
                "MPGATEWAY_ROUTE_QUOTA_COOLDOWN_MAX_SECONDS", "MPGATEWAY_ROUTE_QUOTA_COOLDOWN_MAX",
                "UNICLAUDE_ROUTE_QUOTA_COOLDOWN_MAX_SECONDS", "UNICLAUDE_ROUTE_QUOTA_COOLDOWN_MAX",
            ), 6 * 3600)),
            tos_cooldown=max(60, _env_int(env, ("MPGATEWAY_ANTIGRAVITY_TOS_COOLDOWN", "UNICLAUDE_ANTIGRAVITY_TOS_COOLDOWN"), 6 * 3600)),
            cpa_cooldown_min=max(1, _env_int(env, ("MPGATEWAY_CPA_COOLDOWN_MIN", "UNICLAUDE_CPA_COOLDOWN_MIN"), 5)),
            hard_max=max(60, _env_int(env, ("MPGATEWAY_ROUTE_HARD_COOLDOWN_MAX", "UNICLAUDE_ROUTE_HARD_COOLDOWN_MAX"), 3600)),
        )


class HealthStateError(RuntimeError):
    """Persistent health state could not be read or written."""


def _float(value: Any) -> float:
    try:
        result = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def _breaker_active(entry: Any, now: float) -> bool:
    if isinstance(entry, dict):
        return bool(entry.get("latched")) or _float(entry.get("until")) > now
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return _float(entry) > now
    return False


def _normalize_breaker(entry: Any) -> dict[str, Any]:
    source = entry if isinstance(entry, dict) else {"until": entry}
    return {**copy.deepcopy(source), "reason": source.get("reason") or "account_disabled",
            "latched": bool(source.get("latched")), "candidate": source.get("candidate") or "",
            "opened_at": _float(source.get("opened_at")), "until": _float(source.get("until"))}


class HealthStore:
    """Thread-safe candidate health records with coalesced atomic persistence."""

    def __init__(
        self, path: Path | str | None = None, *, settings: CooldownSettings | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings or CooldownSettings()
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {}
        self._read_error = False
        self._writer = CoalescingJsonWriter(path, self._serialize, name="route-health", indent=2)
        raw, error = read_json_document(self._writer.path)
        if error is not None or (raw is not None and not isinstance(raw, dict)):
            self._read_error = True
            _LOGGER.warning("Route health state is unreadable; starting with empty in-memory state.")
        elif isinstance(raw, dict):
            self._state = {k: v for k, v in raw.items() if isinstance(v, dict)}
            schema = raw.get(SCHEMA_KEY)
            if isinstance(schema, int) and not isinstance(schema, bool):
                self._state[SCHEMA_KEY] = {"version": schema}

    def _serialize(self) -> dict[str, Any]:
        with self._lock:
            state = copy.deepcopy(self._state)
        existing = state.get(SCHEMA_KEY)
        meta = dict(existing) if isinstance(existing, dict) else {}
        meta["version"] = SCHEMA_VERSION
        state[SCHEMA_KEY] = meta
        return state

    def start(self) -> bool:
        """Start the coalescing background writer (no-op without a path)."""
        return self._writer.start()

    def stop(self, timeout: float = 3.0) -> bool:
        """Flush pending state and stop the background writer."""
        return self._writer.stop(timeout)

    def persistence_status(self) -> dict[str, Any]:
        """Report persistence mode, pending versions and read/write errors."""
        return {**self._writer.status(), "read_error": self._read_error}

    # -- reads -------------------------------------------------------------------------
    def record(self, candidate: str) -> dict[str, Any]:
        """Return a copy of one candidate record (empty when unknown)."""
        with self._lock:
            entry = self._state.get(candidate)
            return dict(entry) if isinstance(entry, dict) else {}

    def snapshot(self) -> dict[str, Any]:
        """Return a deep copy of the whole state document (including meta keys)."""
        with self._lock:
            return copy.deepcopy(self._state)

    def cooldown_until(self, *keys: str) -> float:
        """Latest persisted cooldown deadline over the given keys."""
        with self._lock:
            return max((_float((self._state.get(k) or {}).get("cooldown_until")) for k in keys if k), default=0.0)

    def channel_breaker(self, channel: str) -> dict[str, Any] | None:
        """The active breaker of a channel, if any."""
        if not channel:
            return None
        now = self._clock()
        with self._lock:
            breakers = self._state.get(CHANNEL_BREAKERS_KEY)
            entry = breakers.get(channel) if isinstance(breakers, dict) else None
        return _normalize_breaker(entry) if _breaker_active(entry, now) else None

    def channel_breakers(self) -> dict[str, dict[str, Any]]:
        """Every active channel breaker."""
        now = self._clock()
        with self._lock:
            breakers = self._state.get(CHANNEL_BREAKERS_KEY)
            items = dict(breakers) if isinstance(breakers, dict) else {}
        result = {}
        for channel, entry in items.items():
            if not _breaker_active(entry, now):
                continue
            row = _normalize_breaker(entry)
            row.pop("remaining_seconds", None)
            if not row["latched"]:
                row["remaining_seconds"] = math.ceil(row["until"] - now)
            result[str(channel)] = row
        return result

    def is_cooling(self, candidate: str, channel: str = "") -> bool:
        """Whether a candidate is cooling down or behind an open channel breaker."""
        return self.cooldown_until(candidate) > self._clock() or self.channel_breaker(channel) is not None

    def skip_reason(self, candidate: str, *, channel: str = "", species_key: str | None = None) -> str | None:
        """Reach-time skip reason (open breaker or active cooldown), else ``None``."""
        breaker = self.channel_breaker(channel)
        if breaker is not None:
            return f"channel_breaker_open:{channel}:{breaker.get('reason') or 'account_disabled'}"
        until = self.cooldown_until(candidate, species_key or "")
        return f"candidate_cooldown_until={int(until)}" if until > self._clock() else None

    def cooldowns(self) -> dict[str, int]:
        """Active cooldown deadlines keyed by candidate (epoch seconds)."""
        now = self._clock()
        with self._lock:
            return {k: int(_float(v.get("cooldown_until"))) for k, v in self._state.items()
                    if k not in META_KEYS and isinstance(v, dict) and _float(v.get("cooldown_until")) > now}

    def unproven(self) -> dict[str, int]:
        """Consecutive failures of candidates not yet proven healthy again (a lapsed cooldown is not a recovery)."""
        with self._lock:
            return {k: int(v.get("fail_count") or 0) for k, v in self._state.items()
                    if k not in META_KEYS and isinstance(v, dict) and int(v.get("fail_count") or 0) > 0}

    # -- mutations ---------------------------------------------------------------------
    def _editable_locked(self, candidate: str) -> dict[str, Any]:
        entry = self._state.get(candidate)
        record = dict(entry) if isinstance(entry, dict) else {}
        self._state[candidate] = record
        return record

    def mark_success(self, candidate: str) -> None:
        """Reset the failure ladder of a candidate after a delivered answer."""
        now = self._clock()
        with self._lock:
            record = self._editable_locked(candidate)
            record["success_count"] = int(record.get("success_count") or 0) + 1
            record["last_success"] = now
            record["fail_count"] = 0
            record["rate_streak"] = 0
            record["cooldown_until"] = 0
        self._writer.changed()

    def mark_failure(
        self, candidate: str, failure: UpstreamFailure, *, channel: str = "",
        channel_members: Callable[[], Iterable[str]] | None = None,
        channel_of: Callable[[str], str] | None = None,
    ) -> int | None:
        """Apply the cooldown ladder for one failure; returns the applied penalty seconds or ``None``."""
        category = failure.category
        if category not in ("soft", "quota", "rate", "hard"):
            return None
        settings = self.settings
        now = self._clock()
        told = max(0, math.ceil(failure.retry_at - now)) if failure.retry_at is not None else None
        with self._lock:
            record = self._editable_locked(candidate)
            record["last_failure"] = now
            if category == "soft":
                penalty = settings.soft_cooldown
                record["last_soft_failure"] = now
                self._extend_locked(record, now + penalty, penalty)
            elif category == "quota":
                record["last_quota_failure"] = now
                if failure.account_disabled:
                    penalty = max(settings.quota_min, settings.tos_cooldown)
                    self._disable_account_locked(candidate, channel, now, penalty, channel_members, channel_of)
                else:
                    penalty = self._quota_penalty_locked(candidate, record, failure, told)
                    exact = failure.cpa_model_cooldown and told is not None
                    if exact:
                        record["cooldown_until"] = now + penalty
                        record["cooldown_seconds"] = penalty
                    else:
                        self._extend_locked(record, now + penalty, penalty)
            elif category == "rate":
                record["last_rate_failure"] = now
                queue_timeout = failure.local_code == "queue_timeout"
                if told is None and not queue_timeout:
                    streak = int(record.get("rate_streak") or 0) + 1
                    record["rate_streak"] = min(6, streak)
                    penalty = min(settings.rate_probe, settings.rate_cooldown) if streak == 1 else settings.rate_cooldown
                else:
                    penalty = settings.rate_cooldown if told is None else told
                penalty = max(1, min(settings.quota_max, penalty))
                self._extend_locked(record, now + penalty, penalty)
            else:
                fails = int(record.get("fail_count") or 0) + 1
                record["fail_count"] = fails
                penalty = min(settings.hard_max, settings.base_cooldown * (2 ** min(fails - 1, 16)))
                record["cooldown_seconds"] = penalty
                record["cooldown_until"] = now + penalty
        self._writer.changed()
        return penalty

    @staticmethod
    def _extend_locked(record: dict[str, Any], until: float, penalty: int) -> None:
        if until > _float(record.get("cooldown_until")):
            record["cooldown_until"] = until
            record["cooldown_seconds"] = penalty

    def _quota_penalty_locked(
        self, candidate: str, record: dict[str, Any], failure: UpstreamFailure, told: int | None,
    ) -> int:
        settings = self.settings
        clamp = lambda value: max(settings.quota_min, min(settings.quota_max, value))  # noqa: E731
        if failure.cpa_model_cooldown and told is not None:
            return max(settings.cpa_cooldown_min, min(settings.quota_max, told))
        if candidate.startswith("antigravity-") and failure.google_resource == "quota":
            fails = int(record.get("fail_count") or 0) + 1
            record["fail_count"] = min(6, fails)
            if fails < 3:
                cap = settings.quota_min if fails == 1 else settings.quota_min * 2
                return clamp(min(cap, told) if told is not None else cap)
            if told is not None:
                return clamp(told)
            return clamp(settings.base_cooldown * (2 ** (record["fail_count"] - 1)))
        if told is not None:
            return clamp(told)
        fails = int(record.get("fail_count") or 0) + 1
        record["fail_count"] = min(6, fails)
        return clamp(settings.base_cooldown * (2 ** (record["fail_count"] - 1)))

    def open_channel_breaker(
        self, channel: str, *, reason: str, candidate: str = "", ttl_s: int | None = None,
        latched: bool = False, details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Open or extend a channel breaker, without weakening an existing latch."""
        channel = str(channel or "").strip()
        if not channel:
            return {}
        now = self._clock()
        ttl = self.settings.tos_cooldown if ttl_s is None else max(1, int(ttl_s))
        with self._lock:
            record = self._open_channel_breaker_locked(
                channel, now, now + ttl, reason=reason, candidate=candidate, latched=latched, details=details)
        self._writer.changed()
        _LOGGER.warning("Channel breaker opened: channel=%s reason=%s latched=%s",
                        channel, record["reason"], record["latched"])
        return record

    def _open_channel_breaker_locked(
        self, channel: str, now: float, until: float, *, reason: str, candidate: str,
        latched: bool, details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw = self._state.get(CHANNEL_BREAKERS_KEY)
        breakers = dict(raw) if isinstance(raw, dict) else {}
        previous = breakers.get(channel)
        active = _normalize_breaker(previous) if _breaker_active(previous, now) else {}
        deadline = max(until, _float(active.get("until")))
        if active.get("latched") and not (latched and reason == "account_disabled" and active["reason"] != reason):
            record = {**active, "until": deadline}
        else:
            record = {k: copy.deepcopy(v) for k, v in (details or {}).items()
                      if k not in {"remaining_seconds", "reason", "latched", "candidate", "opened_at", "until"}}
            record.update(reason=reason or "channel_breaker", latched=bool(latched),
                          candidate=candidate, opened_at=now, until=deadline)
        breakers[channel] = record
        self._state[CHANNEL_BREAKERS_KEY] = breakers
        return copy.deepcopy(record)

    def _disable_account_locked(
        self, candidate: str, channel: str, now: float, penalty: int,
        channel_members: Callable[[], Iterable[str]] | None,
        channel_of: Callable[[str], str] | None = None,
    ) -> None:
        until = now + penalty
        targets = [candidate]
        latch = channel == GUARDED_CHANNEL
        if latch:
            seen = {candidate}
            names = list(channel_members()) if channel_members is not None else []
            names.extend(k for k in self._state if k not in META_KEYS)
            for name in names:
                if not isinstance(name, str) or not name or name in META_KEYS or name in seen:
                    continue
                matches = (channel_of(name) == channel) if channel_of is not None else name.startswith(f"{channel}-")
                if matches:
                    seen.add(name)
                    targets.append(name)
        for target in targets:
            record = self._editable_locked(target)
            record.setdefault("success_count", 0)
            record["last_failure"] = now
            record["last_quota_failure"] = now
            record["fail_count"] = max(int(record.get("fail_count") or 0), 6)
            self._extend_locked(record, until, penalty)
        if latch:
            self._open_channel_breaker_locked(
                channel, now, until, reason="account_disabled", candidate=candidate, latched=True)

    def clear(self, candidates: Iterable[str] | None = None, *, release_channels: Iterable[str] | None = None,
              timeout: float = 3.0) -> dict[str, list[str]]:
        """Clear cooldowns (all when ``candidates`` is None) and release selected or all channel breakers."""
        if self._read_error:
            raise HealthStateError("health_state_unavailable")
        now = self._clock()
        with self._lock:
            if candidates is None:
                target = {k for k in self._state if k not in META_KEYS}
            else:
                target = {str(c) for c in candidates if str(c) and str(c) not in META_KEYS}
            raw = self._state.get(CHANNEL_BREAKERS_KEY)
            breakers = dict(raw) if isinstance(raw, dict) else {}
            released = set(breakers) if candidates is None else set(breakers).intersection(release_channels or ())
            for channel in released:
                breakers.pop(channel, None)
            for candidate in target:
                record = self._editable_locked(candidate)
                record["fail_count"] = 0
                record["rate_streak"] = 0
                record["cooldown_until"] = 0
                record["cooldown_seconds"] = 0
                record["last_manual_clear"] = now
            if candidates is None or released:
                if breakers:
                    self._state[CHANNEL_BREAKERS_KEY] = breakers
                else:
                    self._state.pop(CHANNEL_BREAKERS_KEY, None)
        try:
            version = self._writer.changed(strict=True)
        except OSError:
            raise HealthStateError("health_state_unavailable") from None
        if not self._writer.wait_written(version, timeout):
            raise HealthStateError("health_state_unavailable")
        return {"cleared": sorted(target), "released_channels": sorted(released)}

    def known_candidates(self) -> set[str]:
        """Candidate keys with a persisted record."""
        with self._lock:
            return {k for k in self._state if k not in META_KEYS}
