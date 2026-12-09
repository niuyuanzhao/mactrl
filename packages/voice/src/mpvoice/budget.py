"""Rolling realtime usage and independent cooldown admission."""

from __future__ import annotations

import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from mpcore.attempts import BreakerStatus, CooldownLedger, _check_finite_nonneg, _check_finite_number


@dataclass(frozen=True, slots=True)
class RealtimeUsage:
    turns: int
    seconds: float
    cost: float


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    usage: RealtimeUsage
    breached: tuple[str, ...]
    cooldown: BreakerStatus
    complete: bool

    @property
    def allowed(self) -> bool:
        """Require complete accounting, window headroom, and cooldown admission."""
        return self.complete and not self.breached and self.cooldown.allowed


class RealtimeBudgetTracker:
    """Account completed usage in (now - window, now] for one scoped target."""

    def __init__(
        self,
        ledger: CooldownLedger,
        key: str,
        *,
        scope: str = "voice-realtime",
        window_s: float = 3600.0,
        cooldown_s: float = 60.0,
        max_turns: int | None = None,
        max_seconds: float | None = None,
        max_cost: float | None = None,
        max_samples: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(scope, str) or not scope.strip() or not isinstance(key, str) or not key.strip():
            raise ValueError("Expected a budget scope and key.")
        window = _check_finite_nonneg(window_s, "window_s")
        if window == 0 or type(max_samples) is not int or max_samples < 1:
            raise ValueError("Window and sample capacity must be positive.")
        if max_turns is not None and (type(max_turns) is not int or max_turns < 0):
            raise ValueError("Turn limit must be a nonnegative integer.")
        self._ledger, self._scope, self._key = ledger, scope, key
        self._clock = clock
        self._window, self._cooldown = window, _check_finite_nonneg(cooldown_s, "cooldown_s")
        self._limits = (
            ("turns", max_turns),
            ("seconds", None if max_seconds is None else _check_finite_nonneg(max_seconds, "max_seconds")),
            ("cost", None if max_cost is None else _check_finite_nonneg(max_cost, "max_cost")),
        )
        self._max_samples = max_samples
        self._samples: deque[tuple[float, RealtimeUsage]] = deque()
        self._last_now = -math.inf
        self._incomplete_since = -math.inf
        self._lock = threading.Lock()

    def record(self, *, turns: int = 1, seconds: float = 0.0, cost: float = 0.0) -> BudgetStatus:
        """Record usage and notify the cooldown ledger when a limit is reached."""
        if type(turns) is not int or turns < 0:
            raise ValueError("Turns must be a nonnegative integer.")
        sample = RealtimeUsage(turns, _check_finite_nonneg(seconds, "seconds"), _check_finite_nonneg(cost, "cost"))
        with self._lock:
            now, cooldown = self._observe()
            if not (sample.turns or sample.seconds or sample.cost):
                return self._status_at(now, cooldown, record_breach=False)
            while self._samples and self._samples[0][0] <= now - self._window:
                self._samples.popleft()
            if len(self._samples) == self._max_samples:
                self._incomplete_since = self._samples.popleft()[0]
            self._samples.append((now, sample))
            return self._status_at(now, cooldown, record_breach=True)

    def status(self) -> BudgetStatus:
        """Observe usage and cooldown at one instant without writing samples or ledger entries."""
        with self._lock:
            now, cooldown = self._observe()
            return self._status_at(now, cooldown, record_breach=False)

    def _observe(self) -> tuple[float, BreakerStatus]:
        observed = max(_check_finite_number(self._clock(), "clock()"), self._last_now)
        cooldown, self._last_now = self._ledger.observe(self._scope, self._key, now=observed)
        return self._last_now, cooldown

    def _status_at(self, now: float, cooldown: BreakerStatus, *, record_breach: bool) -> BudgetStatus:
        cutoff = now - self._window
        samples = [sample for timestamp, sample in self._samples if timestamp > cutoff]
        usage = RealtimeUsage(sum(s.turns for s in samples), sum((s.seconds for s in samples), 0.0),
                              sum((s.cost for s in samples), 0.0))
        breached = tuple(name for name, limit in self._limits if limit is not None and getattr(usage, name) >= limit)
        complete = self._incomplete_since <= cutoff
        if record_breach and (breached or not complete):
            reason = "voice_budget_" + ("_".join(breached) if complete else "incomplete")
            cooldown = self._ledger.record_failure(self._scope, self._key, reason=reason, ttl_seconds=self._cooldown)
        return BudgetStatus(usage, breached, cooldown, complete)


_QUOTA_ERR_RE = re.compile(
    r"usage[ _]limit|rate[ _]limit|insufficient[ _]quota|quota[ _]exceeded|\bquota\b|too many requests|\b429\b",
    re.IGNORECASE,
)
MIN_QUOTA_COOLDOWN_S = 60.0
MAX_QUOTA_COOLDOWN_S = 7 * 86_400.0


def extract_quota_cooldown(
    err_obj: dict[str, Any] | None,
    err_msg: str = "",
    *,
    http_status: int | None = None,
    retry_after: str | None = None,
) -> tuple[bool, float | None, float | None, str]:
    """Classify an upstream realtime error as quota/429 and extract (until_ts, duration_s, reason)."""
    err = err_obj if isinstance(err_obj, dict) else {}
    blob = " ".join(str(x or "") for x in (err.get("type"), err.get("code"), err.get("message"), err_msg)).strip()
    if not (http_status == 429 or _QUOTA_ERR_RE.search(blob)):
        return False, None, None, ""
    until_ts: float | None = None
    duration: float | None = None
    raw_at = err.get("resets_at")
    if isinstance(raw_at, (int, float)) and not isinstance(raw_at, bool) and raw_at > 1_000_000_000:
        until_ts = float(raw_at)
    elif match := re.search(r"resets_at\W+(\d{9,11})", blob):
        until_ts = float(match.group(1))
    if until_ts is None:
        raw_in = err.get("resets_in_seconds")
        if isinstance(raw_in, (int, float)) and not isinstance(raw_in, bool) and raw_in > 0:
            duration = float(raw_in)
        elif match := re.search(r"resets_in_seconds\W+(\d+)", blob):
            duration = float(match.group(1))
        elif retry_after:
            try:
                duration = float(retry_after.strip())
            except ValueError:
                duration = None
    reason = str(err.get("type") or err.get("code") or ("http_429" if http_status == 429 else "usage_limit"))[:64]
    return True, until_ts, duration, reason


class RealtimeQuota:
    """Hourly/daily realtime-second budgets plus quota and consecutive-failure cooldowns.

    Usage windows are two RealtimeBudgetTrackers over one CooldownLedger key; cooldowns are
    wall-clock deadlines in the same ledger so ``status_dict`` reports a stable ``cooldown_until``.
    """

    def __init__(
        self,
        *,
        hourly_limit_s: float = 1200.0,
        daily_limit_s: float = 3600.0,
        default_cooldown_s: float = 900.0,
        failure_threshold: int = 2,
        failure_cooldown_s: float = 600.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._ledger = CooldownLedger(clock=clock)
        self._scope, self._key = "voice-realtime", "cooldown"
        self._hour = RealtimeBudgetTracker(
            CooldownLedger(clock=clock), "hour", window_s=3600.0, cooldown_s=0.0, max_seconds=hourly_limit_s, clock=clock,
        )
        self._day = RealtimeBudgetTracker(
            CooldownLedger(clock=clock), "day", window_s=86_400.0, cooldown_s=0.0, max_seconds=daily_limit_s, clock=clock,
        )
        self._default_cooldown = float(default_cooldown_s)
        self._threshold = max(1, int(failure_threshold))
        self._failure_cooldown = float(failure_cooldown_s)
        self._failures = 0
        self._lock = threading.Lock()

    def record(self, seconds: float) -> None:
        """Account closed realtime connection time."""
        if seconds > 0:
            self._hour.record(turns=1, seconds=seconds)
            self._day.record(turns=1, seconds=seconds)

    def record_success(self) -> None:
        """Reset the consecutive failure counter after a successful realtime turn."""
        with self._lock:
            self._failures = 0

    def record_failure(self, *, reason: str = "server_error") -> bool:
        """Count a non-quota failure; enter the failure cooldown at the threshold and return True then."""
        with self._lock:
            self._failures += 1
            tripped = self._failures >= self._threshold
            if tripped:
                self._failures = 0
        if tripped:
            self.enter_cooldown(duration_s=self._failure_cooldown, reason=f"consecutive_{reason}"[:64])
        return tripped

    def enter_cooldown(self, *, until_ts: float | None = None, duration_s: float | None = None, reason: str = "usage_limit") -> float:
        """Enter (or extend) the cooldown, clamped to [60 s, 7 d]; return the absolute deadline."""
        now = self._clock()
        if until_ts is not None and until_ts > now:
            duration = until_ts - now
        elif duration_s is not None and duration_s > 0:
            duration = duration_s
        else:
            duration = self._default_cooldown
        duration = max(MIN_QUOTA_COOLDOWN_S, min(MAX_QUOTA_COOLDOWN_S, float(duration)))
        status = self._ledger.record_failure(self._scope, self._key, reason=str(reason or "usage_limit")[:64], retry_at=now + duration)
        return status.retry_at or now + duration

    def cooldown(self) -> BreakerStatus:
        """Return the current cooldown verdict without mutating state."""
        return self._ledger.observe(self._scope, self._key)[0]

    def in_cooldown(self) -> bool:
        """Report whether the realtime channel is cooling down."""
        return not self.cooldown().allowed

    def cooldown_remaining_s(self) -> float:
        """Return seconds until the cooldown ends (0 when allowed)."""
        status = self.cooldown()
        return max(0.0, (status.retry_at or 0.0) - self._clock()) if not status.allowed else 0.0

    def usage(self) -> tuple[float, float]:
        """Return (last-hour seconds, last-day seconds)."""
        return self._hour.status().usage.seconds, self._day.status().usage.seconds

    def within_budget(self) -> bool:
        """Allow realtime only outside cooldown and under both usage limits."""
        return not self.in_cooldown() and not self._hour.status().breached and not self._day.status().breached

    def status_dict(self) -> dict[str, Any]:
        """Return the legacy ``realtime_budget`` status object sent in every voice status frame."""
        hour_s, day_s = self.usage()
        status = self.cooldown()
        remaining = self.cooldown_remaining_s()
        return {
            "hour_s": round(hour_s, 1),
            "day_s": round(day_s, 1),
            "within_budget": self.within_budget(),
            "in_cooldown": remaining > 0,
            "cooldown_until": round(status.retry_at, 1) if remaining > 0 and status.retry_at else 0.0,
            "cooldown_remaining_s": round(remaining, 1),
            "cooldown_reason": (status.reason or "") if remaining > 0 else "",
        }
