"""Partitioned provenance ledger and atomic single-use claim store."""

from __future__ import annotations

import copy
import inspect
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from mpcore.attempts import _check_finite_nonneg, _check_finite_number, _check_nonempty_str, _check_strict_int

EvidenceStatus = Literal[
    "verified",
    "claimed",
    "missing",
    "mismatch",
    "expired",
    "used",
]


class EvidenceResult(BaseModel):
    """Typed outcome of a non-consuming verification or atomic single-use claim."""

    model_config = ConfigDict(frozen=True)

    status: EvidenceStatus
    partition: str
    key: str
    witness: Any = None


@dataclass
class _EvidenceEntry:
    witness: Any
    expires_at: float | None
    consumed: bool = False

    def _expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at


class EvidenceStore:
    """Bounded partitioned verification and single-use claims with replay tombstones."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_entries_per_partition: int = 4096,
        max_partitions: int = 256,
    ) -> None:
        self._clock = clock
        self._max_entries = _check_strict_int(max_entries_per_partition, "max_entries_per_partition", minimum=1)
        self._max_partitions = _check_strict_int(max_partitions, "max_partitions", minimum=1)
        self._lock = threading.Lock()
        self._partitions: dict[str, dict[str, _EvidenceEntry]] = {}
        self._clock_hwm: float | None = None

    def _now(self) -> float:
        raw = _check_finite_number(self._clock(), "clock()")
        if self._clock_hwm is None or raw > self._clock_hwm:
            self._clock_hwm = raw
        return self._clock_hwm

    def _evict_expired_locked(self, bucket: dict[str, _EvidenceEntry], now: float) -> int:
        expired_keys = [key for key, entry in bucket.items() if entry._expired(now)]
        for key in expired_keys:
            del bucket[key]
        return len(expired_keys)

    def record(
        self,
        partition: str,
        key: str,
        witness: Any,
        *,
        ttl_seconds: float | None = None,
        evict_active: bool = True,
    ) -> bool:
        _check_nonempty_str(partition, "partition")
        _check_nonempty_str(key, "key")
        if type(evict_active) is not bool:
            raise TypeError("evict_active must be a bool")
        if ttl_seconds is not None:
            ttl_seconds = _check_finite_nonneg(ttl_seconds, "ttl_seconds")

        stored_witness = copy.deepcopy(witness)
        with self._lock:
            now = self._now()
            expires_at = _check_finite_number(now + ttl_seconds, "expires_at") if ttl_seconds is not None else None
            bucket = self._partitions.get(partition)
            if bucket is None:
                if len(self._partitions) >= self._max_partitions:
                    raise RuntimeError("evidence partition capacity exhausted")
                bucket = self._partitions[partition] = {}
            existing = bucket.get(key)
            if existing is not None:
                if not existing._expired(now):
                    return False
                del bucket[key]

            if len(bucket) >= self._max_entries:
                self._evict_expired_locked(bucket, now)
            if len(bucket) >= self._max_entries:
                if not evict_active:
                    return False
                oldest_active = next((k for k, entry in bucket.items() if not entry.consumed), None)
                if oldest_active is None:
                    return False
                del bucket[oldest_active]

            bucket[key] = _EvidenceEntry(witness=stored_witness, expires_at=expires_at)
            return True

    def _lookup_locked(
        self, partition: str, key: str
    ) -> tuple[_EvidenceEntry | None, EvidenceStatus | None]:
        now = self._now()
        bucket = self._partitions.get(partition)
        entry = bucket.get(key) if bucket is not None else None
        if entry is None:
            return None, "missing"
        if entry.consumed:
            return entry, "used"
        if entry._expired(now):
            return entry, "expired"
        return entry, None

    def _lookup_and_check(
        self,
        partition: str,
        key: str,
        expected: Any,
        *,
        matcher: Callable[[Any, Any], bool] | None,
        consume: bool,
    ) -> EvidenceResult:
        _check_nonempty_str(partition, "partition")
        _check_nonempty_str(key, "key")
        if matcher is not None and (
            inspect.iscoroutinefunction(matcher) or inspect.iscoroutinefunction(getattr(matcher, "__call__", None))
        ):
            raise TypeError("matcher must be synchronous")

        with self._lock:
            entry, rejected = self._lookup_locked(partition, key)
            if rejected is not None or entry is None:
                return EvidenceResult(status=rejected or "missing", partition=partition, key=key)
            witness_copy = copy.deepcopy(entry.witness)

        # Isolate the return snapshot from mutations by the comparison.
        return_witness = copy.deepcopy(witness_copy)
        matched = matcher(witness_copy, expected) if matcher is not None else witness_copy == expected
        if type(matched) is not bool:
            if inspect.iscoroutine(matched):
                matched.close()
            raise TypeError("witness comparison must return bool")
        result = EvidenceResult(
            status=("claimed" if consume else "verified") if matched else "mismatch",
            partition=partition,
            key=key,
            witness=return_witness if matched else None,
        )
        if consume:
            with self._lock:
                current, rejected = self._lookup_locked(partition, key)
                if current is not entry:
                    return EvidenceResult(status="missing", partition=partition, key=key)
                if rejected is not None:
                    return EvidenceResult(status=rejected, partition=partition, key=key)
                if matched:
                    entry.consumed = True
        return result

    def match(
        self, partition: str, key: str, expected: Any, *, matcher: Callable[[Any, Any], bool] | None = None
    ) -> EvidenceResult:
        """Verify a witness snapshot without consuming it; retained claims are used even after expiry."""
        return self._lookup_and_check(partition, key, expected, matcher=matcher, consume=False)

    def claim(
        self, partition: str, key: str, expected: Any, *, matcher: Callable[[Any, Any], bool] | None = None
    ) -> EvidenceResult:
        """Claim only the still-active matching entry; used takes precedence over expired."""
        return self._lookup_and_check(partition, key, expected, matcher=matcher, consume=True)

    def prune_partition(self, partition: str) -> int:
        _check_nonempty_str(partition, "partition")
        with self._lock:
            bucket = self._partitions.get(partition)
            if bucket is None:
                return 0
            removed = self._evict_expired_locked(bucket, self._now())
            if not bucket:
                del self._partitions[partition]
            return removed

    def snapshot_counts(self) -> dict[str, int]:
        with self._lock:
            return {part: len(bucket) for part, bucket in self._partitions.items()}
