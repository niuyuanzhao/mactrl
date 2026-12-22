"""``GET /__perf``: windowed performance summaries over the PostgreSQL ``ucp_perf`` store."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from typing import Any, TypeVar

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from mpcore.cache import PoolBusyError, PoolClosedError, WorkPool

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
    """Fixed worker pool for blocking dashboard queries atop ``mpcore.cache.WorkPool``.

    Admits at most ``workers`` concurrent queries with immediate refusal when full
    and a per-call deadline; running synchronous DB work remains an outstanding
    drain obligation until its worker thread actually finishes.
    """

    def __init__(self, workers: int = 4) -> None:
        if type(workers) is not int or workers < 1:
            raise ValueError("workers must be a positive integer")
        self._workers = workers
        self._pool = WorkPool(max_workers=workers, queue_capacity=0)
        self._lock = threading.Lock()
        self._accepting = True
        self._completed = self._rejected = self._expired = 0

    async def run(self, fn: Callable[..., T], *args: Any, timeout_s: float, **kwargs: Any) -> T:
        """Run ``fn`` on a worker; raise PerfQueryBusy when full/closed and TimeoutError past deadline."""
        with self._lock:
            if not self._accepting:
                self._rejected += 1
                raise PerfQueryBusy()
            pool = self._pool
            loop = getattr(pool, "_loop", None)
            if loop is not None and loop.is_closed() and pool.pending_count == 0:
                pool.shutdown(wait=False)
                pool = self._pool = WorkPool(max_workers=self._workers, queue_capacity=0)

        def on_settled(ran: bool) -> None:
            if ran:
                with self._lock:
                    self._completed += 1

        try:
            call = (lambda: fn(*args, **kwargs)) if kwargs else fn
            call_args = () if kwargs else args
            return await pool.try_submit(call, *call_args, timeout=timeout_s, on_settled=on_settled)
        except (PoolBusyError, PoolClosedError):
            with self._lock:
                self._rejected += 1
            raise PerfQueryBusy() from None
        except TimeoutError:
            with self._lock:
                self._expired += 1
            raise

    def status(self) -> dict[str, Any]:
        """Return worker capacity, active/pending drain obligations, and refusal/expiry counts."""
        with self._lock:
            pool = self._pool
            return {
                "workers": self._workers, "capacity": self._workers,
                "pending": pool.pending_count, "active": pool.active_count,
                "completed": self._completed, "rejected": self._rejected,
                "expired": self._expired, "accepting": self._accepting,
            }

    def close(self) -> None:
        """Stop admitting queries; running queries finish on their worker threads."""
        with self._lock:
            self._accepting = False
            pool = self._pool
        pool.shutdown(wait=False, cancel_futures=True)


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
