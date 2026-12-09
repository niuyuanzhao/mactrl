"""Single-owner exclusive lease with generation checks and takeover eviction."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict


class LeaseGrant(BaseModel):
    model_config = ConfigDict(frozen=True)

    holder_id: str
    generation: int
    acquired_at: float
    metadata: dict[str, Any] = {}


class LeaseState(BaseModel):
    model_config = ConfigDict(frozen=True)

    holder: LeaseGrant | None
    generation: int


class LeaseRejectedError(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class ExclusiveLease:
    """Thread-safe single-owner lease with passive refusal and takeover eviction."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._holder: LeaseGrant | None = None
        self._generation = 0
        self.last_evict_error: BaseException | None = None

    def acquire(
        self,
        holder_id: str,
        *,
        passive: bool = False,
        metadata: dict[str, Any] | None = None,
        on_evict: Callable[[LeaseGrant], None] | None = None,
    ) -> tuple[LeaseGrant, LeaseGrant | None]:
        if not holder_id:
            raise ValueError("holder_id must be nonempty")
        with self._lock:
            previous = self._holder
            if passive and previous is not None:
                raise LeaseRejectedError(409, f"lease already held by {previous.holder_id}")
            self._generation += 1
            grant = LeaseGrant(
                holder_id=holder_id,
                generation=self._generation,
                acquired_at=self._clock(),
                metadata=dict(metadata) if metadata is not None else {},
            )
            self._holder = grant
            self.last_evict_error = None
        if previous is not None and on_evict is not None:
            try:
                on_evict(previous)
            except Exception as exc:
                with self._lock:
                    self.last_evict_error = exc
        return grant, previous

    def verify(self, holder_id: str, generation: int) -> bool:
        if type(generation) is not int:
            return False
        with self._lock:
            return (
                self._holder is not None
                and self._holder.holder_id == holder_id
                and self._holder.generation == generation
            )

    def release(self, holder_id: str, generation: int) -> bool:
        if type(generation) is not int:
            return False
        with self._lock:
            if (
                self._holder is None
                or self._holder.holder_id != holder_id
                or self._holder.generation != generation
            ):
                return False
            self._holder = None
            return True

    def snapshot(self) -> LeaseState:
        with self._lock:
            return LeaseState(holder=self._holder, generation=self._generation)
