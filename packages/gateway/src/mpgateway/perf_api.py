"""``GET /__perf``: windowed performance summaries over the PostgreSQL ``ucp_perf`` store."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .perf_pg import PostgresPerfStore
from .telemetry import BoundedTelemetrySink

T = TypeVar("T")
_LOGGER = logging.getLogger(__name__)
_ALLOWED = frozenset({"window", "kind", "limit", "route", "channel", "candidate", "model", "role", "request_id"})
_VALUE = re.compile(r"[a-zA-Z0-9_./:@+(),=~\-]{1,192}")
_NO_STORE = {"Cache-Control": "no-store"}
_RETRY = {"Retry-After": "1", "Cache-Control": "no-store"}


class PerfQueryBusy(Exception):
    """All query workers are occupied; the caller should retry."""


class PerfQueryPool:
    """Fixed worker pool for blocking dashboard queries: immediate refusal when full, per-call deadline.

    A worker slot stays occupied until its query actually finishes, even after
    the waiting request timed out, so a slow database cannot accumulate threads.
    ``mpcore.cache.WorkPool`` waits for a slot instead of refusing and has no
    status counters, so this pool uses the standard executor directly.
    """

    def __init__(self, workers: int = 4) -> None:
        if type(workers) is not int or workers < 1:
            raise ValueError("workers must be a positive integer")
        self._workers = workers
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mpgateway-perf-query")
        self._lock = threading.Lock()
        self._accepting = True
        self._pending = self._active = self._completed = self._rejected = self._expired = 0

    async def run(self, fn: Callable[..., T], *args: Any, timeout_s: float, **kwargs: Any) -> T:
        """Run ``fn`` on a worker; raise PerfQueryBusy when full and TimeoutError past the deadline."""
        with self._lock:
            if not self._accepting or self._pending >= self._workers:
                self._rejected += 1
                raise PerfQueryBusy()
            self._pending += 1

        def job() -> T:
            with self._lock:
                self._active += 1
            try:
                return fn(*args, **kwargs)
            finally:
                with self._lock:
                    self._active -= 1

        def finished(_: Future) -> None:
            with self._lock:
                self._pending -= 1
                self._completed += 1

        try:
            future = self._executor.submit(job)
        except BaseException:
            with self._lock:
                self._pending -= 1
            raise
        future.add_done_callback(finished)
        waiter = asyncio.wrap_future(future)
        waiter.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        try:
            return await asyncio.wait_for(asyncio.shield(waiter), timeout_s)
        except TimeoutError:
            future.cancel()
            with self._lock:
                self._expired += 1
            raise

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"workers": self._workers, "capacity": self._workers, "pending": self._pending,
                    "active": self._active, "completed": self._completed, "rejected": self._rejected,
                    "expired": self._expired, "accepting": self._accepting}

    def close(self) -> None:
        """Stop admitting queries; running queries finish on their worker threads."""
        with self._lock:
            self._accepting = False
        self._executor.shutdown(wait=False, cancel_futures=True)


def perf_query_params(request: Request) -> dict[str, str]:
    """Validate the exact ``/__perf`` query vocabulary; raise ValueError on any unknown or repeated key."""
    values: dict[str, str] = {}
    for key, value in request.query_params.multi_items():
        if key in values or key not in _ALLOWED or not _VALUE.fullmatch(value):
            raise ValueError("invalid_query")
        values[key] = value
    if values.get("window", "1h") not in {"1h", "24h", "7d"} or values.get("kind", "request") not in {"request", "attempt"}:
        raise ValueError("invalid_query")
    if "limit" in values and (not values["limit"].isdigit() or not 1 <= int(values["limit"]) <= 100):
        raise ValueError("invalid_query")
    return values


def build_perf_router(
    store: PostgresPerfStore | None, *, telemetry: BoundedTelemetrySink | None = None,
    pool: PerfQueryPool | None = None, timeout_s: float = 4.0,
) -> APIRouter:
    """Build the ``/__perf`` router; ``store=None`` serves the disabled response.

    The caller owns ``pool`` and closes it at shutdown; a private pool is
    created when none is supplied.
    """
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    router = APIRouter()
    query_pool = pool if pool is not None else (PerfQueryPool() if store is not None else None)

    @router.get("/__perf")
    async def perf(request: Request) -> JSONResponse:
        if store is None or query_pool is None:
            return JSONResponse({"available": False, "error": "disabled"}, status_code=503)
        try:
            params = perf_query_params(request)
            options: dict[str, Any] = {key: params.pop(key) for key in ("window", "kind", "request_id") if key in params}
            options["limit"] = int(params.pop("limit", "50"))
            try:
                data = await query_pool.run(store.query, filters=params, timeout_s=timeout_s, **options)
            except PerfQueryBusy:
                return JSONResponse({"available": False, "error": "busy"}, status_code=503, headers=_RETRY)
            except TimeoutError:
                return JSONResponse({"available": False, "error": "timeout"}, status_code=504, headers=_RETRY)
            if telemetry is not None:
                view = telemetry.queue_view()
                data["queue"] = {"depth": view["outstanding"], "pending": view["queued"],
                                 "capacity": view["max_items"], "dropped": view["counts"].get("dropped", 0)}
            return JSONResponse(data, status_code=200 if data.get("available") is True else 503, headers=_NO_STORE)
        except ValueError:
            return JSONResponse({"available": False, "error": "invalid_query"}, status_code=400)
        except Exception as exc:
            _LOGGER.warning("Performance query failed: %s", type(exc).__name__)
            return JSONResponse({"available": False, "error": "unavailable"}, status_code=503)

    return router
