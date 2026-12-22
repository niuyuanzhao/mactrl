"""Hot-reloaded configuration & CPA log sentinel for Antigravity VIOLATIVE safetySignals.

Tails the CLIProxyAPI log file (rotation- and truncation-safe, starting at EOF on
first open so historical entries never replay on restart) and tracks `safetySignals`
`*=VIOLATIVE` occurrences in a configurable sliding window. When the window hits
`trip_threshold`, invokes `on_trip` so UCP opens the `antigravity` channel circuit
breaker before cumulative violations escalate to an account disable.

Design invariants (matching `subagent_policy.py` and `decision_policy.py`):
- Pure stdlib only (host-safe so `workspace/server.py` can import directly).
- Strict schema validation (`validate(doc) -> dict`, raising `Invalid(ValueError)`).
- Never stores, returns, or logs raw log lines (prevents leaking emails/tokens/paths).
"""
from __future__ import annotations

import collections
import copy
import logging
import math
import os
import re
import stat
import threading
import time
from typing import Any, Callable, Iterable

_LOGGER = logging.getLogger(__name__)
GUARDED_CHANNEL = "antigravity"

ALLOWED_VERDICTS: tuple[str, ...] = (
    "introspectionVerdicts",
    "sybillVerdicts",
    "embeddingVerdicts",
)

DEFAULT_POLICY: dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "log_path": "/cpa-logs/main.log",
    "poll_interval_s": 2.0,
    "window_seconds": 600,
    # 30 hits in 10 minutes catches a sustained burst within minutes while tolerating
    # isolated incidental probe hits.
    "trip_threshold": 30,
    "breaker_ttl_s": 3600,
    # Once tripped, stay locked until an operator releases it; the default carries this so a
    # missing or broken policy file cannot fall back to hourly auto-release.
    "latch_breaker": True,
    # introspectionVerdicts is noisy UI/agent-monitoring telemetry on clean coding traffic, so it
    # stays observe-only (counted in totals/by_verdict) and only sybill/embedding trip by default.
    "verdicts": ["sybillVerdicts", "embeddingVerdicts"],
}

_TOP_KEYS = {
    "_comment",
    "version",
    "enabled",
    "log_path",
    "poll_interval_s",
    "window_seconds",
    "trip_threshold",
    "breaker_ttl_s",
    "latch_breaker",
    "verdicts",
}

_SAFETY_SIGNALS_RE = re.compile(r"\bsafetySignals\b")
_VIOLATIVE_VERDICT_RE = re.compile(
    r"\b(introspectionVerdicts|sybillVerdicts|embeddingVerdicts)=VIOLATIVE\b"
)

_MAX_READ_BYTES = 4 * 1024 * 1024  # 4 MiB per poll tick
_MAX_PARTIAL_BYTES = 256 * 1024


class Invalid(ValueError):
    pass


def _flag(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise Invalid(f"{where}_not_a_boolean")
    return value


def _int_range(value: Any, low: int, high: int, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not (low <= value <= high):
        raise Invalid(f"{where}_out_of_range")
    return value


def _float_range(value: Any, low: float, high: float, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Invalid(f"{where}_not_a_number")
    if not (low <= value <= high):
        raise Invalid(f"{where}_out_of_range")
    return float(value)


def _log_path(value: Any, where: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or not value.startswith("/")
        or "\r" in value
        or "\n" in value
        or "\x00" in value
    ):
        raise Invalid(f"{where}_invalid")
    return value


def _verdict_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise Invalid(f"{where}_must_be_nonempty_list")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or item not in ALLOWED_VERDICTS:
            raise Invalid(f"{where}_unknown_verdict")
        if item in seen:
            raise Invalid(f"{where}_duplicate_verdict")
        seen.add(item)
        out.append(item)
    return out


def validate(doc: Any) -> dict[str, Any]:
    """Validate and normalize an agy-safety-policy.json object against defaults."""
    if not isinstance(doc, dict):
        raise Invalid("agy_safety_policy_not_an_object")
    if set(doc) - _TOP_KEYS:
        raise Invalid("agy_safety_policy_unknown_field")
    if "_comment" in doc and not isinstance(doc["_comment"], str):
        raise Invalid("agy_safety_policy_comment_not_a_string")

    out = copy.deepcopy(DEFAULT_POLICY)

    if "version" in doc:
        out["version"] = _int_range(doc["version"], 1, 1, "version")
    if "enabled" in doc:
        out["enabled"] = _flag(doc["enabled"], "enabled")
    if "log_path" in doc:
        out["log_path"] = _log_path(doc["log_path"], "log_path")
    if "poll_interval_s" in doc:
        out["poll_interval_s"] = _float_range(doc["poll_interval_s"], 0.5, 60.0, "poll_interval_s")
    if "window_seconds" in doc:
        out["window_seconds"] = _int_range(doc["window_seconds"], 30, 86400, "window_seconds")
    if "trip_threshold" in doc:
        out["trip_threshold"] = _int_range(doc["trip_threshold"], 1, 100, "trip_threshold")
    if "breaker_ttl_s" in doc:
        out["breaker_ttl_s"] = _int_range(doc["breaker_ttl_s"], 60, 604800, "breaker_ttl_s")
    if "latch_breaker" in doc:
        out["latch_breaker"] = _flag(doc["latch_breaker"], "latch_breaker")
    if "verdicts" in doc:
        out["verdicts"] = _verdict_list(doc["verdicts"], "verdicts")

    return out


def parse_violative_line(
    line: str,
    allowed_verdicts: Iterable[str] | None = None,
) -> list[str]:
    """Extract matched VIOLATIVE verdict names from a single CPA log line.

    Requires `safetySignals` context on the line and returns only canonical
    verdict names (never raw line content).
    """
    if not isinstance(line, str) or not line:
        return []
    if not _SAFETY_SIGNALS_RE.search(line):
        return []
    matches = _VIOLATIVE_VERDICT_RE.findall(line)
    if not matches:
        return []
    if allowed_verdicts is None:
        return list(matches)
    allowed = set(allowed_verdicts)
    return [v for v in matches if v in allowed]


class AgySafetySentinel:
    """Thread-safe, rotation-safe, EOF-boot CPA log sentinel for VIOLATIVE verdicts."""

    def __init__(
        self,
        get_policy: Callable[[], dict[str, Any]],
        on_trip: Callable[[dict[str, Any]], None],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._get_policy = get_policy
        self._on_trip = on_trip
        self._clock = clock
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._initialized_path: str | None = None
        self._dev: int | None = None
        self._ino: int | None = None
        self._offset: int = 0
        self._partial: bytes = b""

        self._log_path: str = str(DEFAULT_POLICY["log_path"])
        self._log_readable: bool = False
        self._last_window_seconds: int = int(DEFAULT_POLICY["window_seconds"])

        self._window: collections.deque[tuple[float, str]] = collections.deque()
        self._total_hits: int = 0
        self._by_verdict: dict[str, int] = {v: 0 for v in ALLOWED_VERDICTS}
        self._last_hit_at: float | None = None
        self._last_trip_at: float | None = None
        self._trips: int = 0

    def _safe_policy(self) -> dict[str, Any]:
        try:
            raw = self._get_policy()
            if isinstance(raw, dict):
                return raw
        except Exception as exc:
            _LOGGER.warning("Safety policy read failed: %s", type(exc).__name__)
        return copy.deepcopy(DEFAULT_POLICY)

    def _prune_locked(self, now: float, window_seconds: int) -> None:
        cutoff = now - float(window_seconds)
        while self._window and self._window[0][0] < cutoff:
            self._window.popleft()

    def _status_locked(self, now: float | None = None) -> dict[str, Any]:
        if now is None:
            now = float(self._clock())
        self._prune_locked(now, self._last_window_seconds)
        running = bool(self._thread is not None and self._thread.is_alive())
        return {
            "running": running,
            "channel": GUARDED_CHANNEL,
            "log_path": self._log_path,
            "log_readable": self._log_readable,
            "window_hits": len(self._window),
            "total_hits": self._total_hits,
            "by_verdict": {v: self._by_verdict.get(v, 0) for v in ALLOWED_VERDICTS},
            "last_hit_at": self._last_hit_at,
            "last_trip_at": self._last_trip_at,
            "trips": self._trips,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            t = threading.Thread(
                target=self._run_loop,
                name="agy-safety-sentinel",
                daemon=True,
            )
            self._thread = t
            t.start()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is None:
            return True
        t.join(timeout=timeout)
        alive = t.is_alive()
        if not alive:
            with self._lock:
                if self._thread is t:
                    self._thread = None
        return not alive

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                _LOGGER.warning("Safety sentinel poll failed: %s", type(exc).__name__)
            policy = self._safe_policy()
            try:
                interval = float(policy.get("poll_interval_s", DEFAULT_POLICY["poll_interval_s"]))
            except (TypeError, ValueError):
                interval = float(DEFAULT_POLICY["poll_interval_s"])
            if not math.isfinite(interval):
                interval = float(DEFAULT_POLICY["poll_interval_s"])
            interval = max(0.1, min(60.0, interval))
            self._stop_event.wait(interval)

    def poll_once(self) -> dict[str, Any]:
        """Run one deterministic poll tick: tail new log lines and trip if threshold reached."""
        with self._poll_lock:
            return self._poll_once_serialized()

    def _poll_once_serialized(self) -> dict[str, Any]:
        policy = self._safe_policy()
        enabled = bool(policy.get("enabled", DEFAULT_POLICY["enabled"]))
        log_path = str(policy.get("log_path") or DEFAULT_POLICY["log_path"])
        window_seconds = int(policy.get("window_seconds", DEFAULT_POLICY["window_seconds"]))
        trip_threshold = int(policy.get("trip_threshold", DEFAULT_POLICY["trip_threshold"]))
        breaker_ttl_s = int(policy.get("breaker_ttl_s", DEFAULT_POLICY["breaker_ttl_s"]))
        latch_breaker = bool(policy.get("latch_breaker", DEFAULT_POLICY["latch_breaker"]))
        verdicts_raw = policy.get("verdicts")
        trip_verdicts: frozenset[str] = frozenset(
            verdicts_raw if isinstance(verdicts_raw, (list, tuple)) else ALLOWED_VERDICTS
        )

        now = float(self._clock())
        with self._lock:
            self._log_path = log_path
            self._last_window_seconds = window_seconds
            self._prune_locked(now, window_seconds)
            initialized_path = self._initialized_path
            prev_dev, prev_ino, prev_offset, prev_partial = self._dev, self._ino, self._offset, self._partial

        readable = False
        new_init_path: str | None = initialized_path
        new_dev, new_ino, new_offset, new_partial = prev_dev, prev_ino, prev_offset, prev_partial
        observed_verdicts: list[str] = []
        chunk = b""

        try:
            f = open(log_path, "rb", opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK))
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and initialized_path != log_path:
                # File does not exist yet on first sight of this path; if it is
                # created later, start reading from offset 0.
                new_init_path, new_dev, new_ino, new_offset, new_partial = log_path, None, None, 0, b""
            with self._lock:
                self._log_readable = False
                self._initialized_path = new_init_path
                self._dev, self._ino, self._offset, self._partial = new_dev, new_ino, new_offset, new_partial
                return self._status_locked(now)

        with f:
            try:
                st = os.fstat(f.fileno())
            except OSError:
                with self._lock:
                    self._log_readable = False
                    return self._status_locked(now)
            if not stat.S_ISREG(st.st_mode):
                with self._lock:
                    self._log_readable = False
                    return self._status_locked(now)
            readable = True
            if initialized_path != log_path:
                # First open of an existing file: jump straight to EOF so
                # pre-existing historical VIOLATIVE lines are never replayed.
                new_init_path, new_dev, new_ino, new_offset, new_partial = log_path, st.st_dev, st.st_ino, st.st_size, b""
            else:
                if st.st_ino != prev_ino or st.st_dev != prev_dev or st.st_size < prev_offset:
                    new_dev, new_ino, new_offset, new_partial = st.st_dev, st.st_ino, 0, b""
                if not enabled:
                    # Advance to EOF while disabled so re-enabling won't replay stale hits.
                    new_offset, new_partial = st.st_size, b""
                elif st.st_size > new_offset:
                    try:
                        f.seek(new_offset)
                        chunk = f.read(_MAX_READ_BYTES)
                        new_offset += len(chunk)
                    except OSError:
                        with self._lock:
                            self._log_readable = False
                            return self._status_locked(now)

        if chunk:
            parts = (new_partial + chunk).split(b"\n")
            tail = parts[-1]
            new_partial = tail[-_MAX_PARTIAL_BYTES:] if len(tail) > _MAX_PARTIAL_BYTES else tail
            for raw_line in parts[:-1]:
                if b"VIOLATIVE" not in raw_line or b"safetySignals" not in raw_line:
                    continue
                observed_verdicts.extend(
                    parse_violative_line(raw_line.decode("utf-8", errors="replace"), ALLOWED_VERDICTS)
                )

        trip_payload: dict[str, Any] | None = None
        with self._lock:
            self._log_readable = readable
            self._initialized_path = new_init_path
            self._dev, self._ino, self._offset, self._partial = new_dev, new_ino, new_offset, new_partial
            if observed_verdicts:
                for verdict in observed_verdicts:
                    self._total_hits += 1
                    self._by_verdict[verdict] = self._by_verdict.get(verdict, 0) + 1
                    self._last_hit_at = now
                    if verdict in trip_verdicts:
                        self._window.append((now, verdict))
                self._prune_locked(now, window_seconds)
                if len(self._window) >= trip_threshold:
                    count = len(self._window)
                    verdicts_seen = sorted({v for _, v in self._window})
                    self._window.clear()
                    self._trips += 1
                    self._last_trip_at = now
                    trip_payload = {
                        "reason": "safety_signals_violative",
                        "window_hits": count,
                        "window_seconds": window_seconds,
                        "trip_threshold": trip_threshold,
                        "breaker_ttl_s": breaker_ttl_s,
                        "latch_breaker": latch_breaker,
                        "by_verdict": {v: self._by_verdict.get(v, 0) for v in ALLOWED_VERDICTS},
                        "verdicts_seen": verdicts_seen,
                        "triggered_at": now,
                    }
            snap = self._status_locked(now)

        if trip_payload is not None:
            self._on_trip(trip_payload)

        return snap
