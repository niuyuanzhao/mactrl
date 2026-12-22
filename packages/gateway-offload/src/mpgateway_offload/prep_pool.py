"""Bounded synchronous preparation work with fail-fast admission and a cooperative per-request deadline.

The executor and its slots are the shared ``mpcore.cache.WorkPool``; this layer adds the offload
policy on top: a full pool rejects at once (``WorkBusy``) instead of queueing the client's prompt
behind other preparations, and every job carries its deadline in a context variable so a
synchronous step checks ``remaining()`` before starting the next blocking operation. A timed-out
waiter does not kill its thread: the slot stays occupied until the job really ends, and a job
whose requester left stops at its next ``remaining()`` check.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

from mpcore.cache import WorkPool

T = TypeVar("T")


class WorkExpired(TimeoutError):
    """The per-request preparation deadline passed (or the requester left)."""


class WorkBusy(Exception):
    """The pool is full or closed; nothing was queued."""


_BUDGET: contextvars.ContextVar[tuple[float, threading.Event] | None] = contextvars.ContextVar(
    "offload_preparation_budget", default=None)


def require_time(deadline: float) -> float:
    """Seconds left before ``deadline``; raises ``WorkExpired`` when none are."""
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise WorkExpired("preparation_budget_exhausted")
    return seconds


def remaining(default: float | None = None) -> float | None:
    """Inside a pool job: seconds left (capped by ``default``), raising when expired or abandoned.

    Outside a pool job it returns ``default`` unchanged, so synchronous helpers stay callable directly.
    """
    budget = _BUDGET.get()
    if budget is None:
        return default
    deadline, stopped = budget
    if stopped.is_set():
        raise WorkExpired("preparation_budget_exhausted")
    seconds = require_time(deadline)
    return min(seconds, default) if default is not None else seconds


class PreparationPool:
    """``workers`` threads plus ``queued`` waiting jobs; anything beyond that is refused immediately."""

    def __init__(self, workers: int = 2, queued: int = 4) -> None:
        if type(workers) is not int or workers < 1 or type(queued) is not int or queued < 0:
            raise ValueError("invalid_worker_limits")
        self.workers = workers
        self.capacity = workers + queued
        self._pool = WorkPool(max_workers=workers, queue_capacity=queued)
        self._lock = threading.Lock()
        self.accepting = True
        self.pending = self.active = self.completed = self.rejected = self.expired = 0

    async def run(self, fn: Callable[..., T], *args: Any, deadline: float, **kwargs: Any) -> T:
        """Run ``fn`` in the pool before ``deadline``; ``WorkBusy`` when full, ``WorkExpired`` when late."""
        require_time(deadline)
        with self._lock:
            if not self.accepting or self.pending >= self.capacity:
                self.rejected += 1
                raise WorkBusy("preparation_pool_full")
            self.pending += 1
        stopped = threading.Event()
        started = threading.Event()
        settled = False

        def on_settled(ran: bool) -> None:
            nonlocal settled
            with self._lock:
                if settled:
                    return
                settled = True
                self.pending -= 1
                if ran or started.is_set():
                    self.completed += 1

        def work() -> T:
            started.set()
            token = _BUDGET.set((deadline, stopped))
            try:
                remaining()
                with self._lock:
                    self.active += 1
                try:
                    result = fn(*args, **kwargs)
                    remaining()
                    return result
                finally:
                    with self._lock:
                        self.active -= 1
            finally:
                _BUDGET.reset(token)

        try:
            result = await self._pool.submit(
                work, timeout=max(0.0, deadline - time.monotonic()), on_settled=on_settled
            )
        except asyncio.CancelledError:
            stopped.set()
            raise
        except TimeoutError:
            stopped.set()
            with self._lock:
                self.expired += 1
            raise WorkExpired("preparation_budget_exhausted") from None
        except RuntimeError:
            if started.is_set():
                raise
            with self._lock:
                self.rejected += 1
            raise WorkBusy("preparation_pool_closed") from None
        require_time(deadline)
        return result

    def status(self) -> dict[str, Any]:
        """Counters for ``/__routes`` ``preparation_pool``."""
        with self._lock:
            return {"workers": self.workers, "capacity": self.capacity, "pending": self.pending,
                    "active": self.active, "completed": self.completed, "rejected": self.rejected,
                    "expired": self.expired, "accepting": self.accepting}

    def close(self, *, wait: bool = False) -> None:
        """Stop admission and cancel queued work (running jobs finish at their deadline at the latest)."""
        with self._lock:
            self.accepting = False
        self._pool.shutdown(wait=wait, cancel_futures=True)
