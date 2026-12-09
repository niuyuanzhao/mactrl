"""Worker-side release control: the private ``/__lifecycle`` endpoints and generation fencing.

The release coordinator reaches these endpoints only from inside the worker
container (loopback); the frontdoor also refuses ``/__lifecycle`` publicly.
Draining never cancels admitted work and never times out back to serving.
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from mpcore.lease import LeaseRejectedError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .admission import AdmissionBarrier

VERSION = 1
EXPECTED_HEADER = b"x-ucp-expected-worker"
GENERATION_HEADER = b"x-ucp-worker-generation"
LIFECYCLE_PREFIX = "/__lifecycle"
_OWNER = re.compile(r"[A-Za-z0-9_-]{1,128}")
CounterProbe = Callable[[], Mapping[str, Any]]


def _loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _known(value: Any) -> bool:
    return type(value) is int and value >= 0


@dataclass
class _LifecycleState:
    barrier: AdmissionBarrier
    queues: Mapping[str, CounterProbe]
    work: Mapping[str, CounterProbe]
    persistence: CounterProbe | None
    lock: threading.Lock = field(default_factory=threading.Lock)
    drops_at_drain: int = 0

    def _queue_totals(self) -> tuple[dict[str, Any], bool]:
        outstanding = in_flight = dropped = 0
        known = True
        last_error = None
        for probe in self.queues.values():
            try:
                view = dict(probe())
            except Exception:
                known = False
                continue
            counts = view.get("counts") or {}
            values = (view.get("outstanding"), view.get("in_flight"), counts.get("dropped", 0))
            if not all(_known(v) for v in values):
                known = False
                continue
            outstanding += values[0]
            in_flight += values[1]
            dropped += values[2]
            last_error = last_error or view.get("last_error")
        return {"outstanding": outstanding, "in_flight": in_flight, "counts": {"dropped": dropped},
                "last_error": last_error}, known

    def _work_totals(self) -> tuple[dict[str, int], bool]:
        pending = active = 0
        known = True
        for probe in self.work.values():
            try:
                view = dict(probe())
            except Exception:
                known = False
                continue
            if not (_known(view.get("pending", 0)) and _known(view.get("active", 0))):
                known = False
                continue
            pending += view.get("pending", 0)
            active += view.get("active", 0)
        return {"pending": pending, "active": active}, known

    def _persistence(self) -> dict[str, Any]:
        if self.persistence is None:
            return {"known": True, "outstanding": 0, "in_flight": 0}
        try:
            view = dict(self.persistence())
            out = {"outstanding": view["outstanding"], "in_flight": view["in_flight"]}
        except Exception:
            return {"known": False}
        if not all(_known(v) for v in out.values()):
            return {"known": False}
        return {"known": True, **out}

    def _snapshot(self) -> dict[str, Any]:
        logs, logs_known = self._queue_totals()
        work, work_known = self._work_totals()
        persistence = self._persistence()
        barrier = self.barrier.snapshot()
        drops = logs["counts"]["dropped"]
        with self.lock:
            no_drops = logs_known and (barrier.state == "serving" or drops <= self.drops_at_drain)
        faults = [] if no_drops or not logs_known else ["log_records_lost"]
        idle = (barrier.active == 0 and barrier.cleanup_pending == 0 and work_known and logs_known
                and work["pending"] == 0 and work["active"] == 0 and logs["outstanding"] == 0
                and logs["in_flight"] == 0 and persistence.get("known") is True
                and persistence.get("outstanding") == 0 and persistence.get("in_flight") == 0
                and no_drops and not faults)
        return {
            "version": VERSION, "boot_id": barrier.worker_generation, "role": "worker",
            "state": barrier.state, "owner": barrier.owner if barrier.state != "serving" else None,
            "roots": barrier.active, "children": 0, "resources": barrier.cleanup_pending,
            "background": work["active"], "cleanup_failed": 0, "work_pool": work, "logs": logs,
            "persistence": persistence, "accounting_intact": bool(no_drops), "drain_faults": faults,
            "ready": bool(barrier.state in ("draining", "sealed") and idle), "idle": bool(idle),
        }

    def _command(self, action: str, owner: Any, boot: Any) -> dict[str, Any]:
        snap = self.barrier.snapshot()
        if not (isinstance(owner, str) and _OWNER.fullmatch(owner)) or boot != snap.worker_generation:
            raise _ControlError("owner_or_generation_mismatch")
        if action == "drain":
            if snap.state != "serving":
                if snap.owner != owner:
                    raise _ControlError("owned_by_another_update")
                return self._snapshot()
            if snap.owner not in (None, owner):
                raise _ControlError("owned_by_another_update")
            logs, _ = self._queue_totals()
            with self.lock:
                self.drops_at_drain = logs["counts"]["dropped"]
            self.barrier.begin_drain(owner)
        elif action == "seal":
            if snap.owner != owner or snap.state not in ("draining", "sealed"):
                raise _ControlError("not_draining_for_owner")
            if not self._snapshot()["ready"]:
                raise _ControlError("work_still_active")
            try:
                self.barrier.seal(owner, snap.generation)
            except RuntimeError:
                raise _ControlError("work_arrived_during_seal") from None
        elif action == "resume":
            if snap.state != "serving":
                if snap.owner != owner:
                    raise _ControlError("owned_by_another_update")
                self.barrier.resume(owner, snap.generation)
        else:
            raise _ControlError("unknown_command", 400)
        return self._snapshot()


class _ControlError(Exception):
    """Refusal with a fixed code; ``args`` is ``(code,)`` or ``(code, http_status)``."""


def build_release_router(
    barrier: AdmissionBarrier, *, queues: Mapping[str, CounterProbe] | None = None,
    work: Mapping[str, CounterProbe] | None = None, persistence: CounterProbe | None = None,
) -> APIRouter:
    """Build the loopback-only worker lifecycle API used by ``mpgateway.release``.

    ``GET /__lifecycle/status`` reports the barrier, delivery queues
    (``{outstanding, in_flight, counts.dropped}``), work pools
    (``{pending, active}``) and persistence (``{outstanding, in_flight}``).
    ``POST /__lifecycle/{drain,seal,resume}`` take ``{"owner", "boot"}``;
    ``boot`` must equal the worker generation. Seal requires every counter to
    be known and zero and no accounting loss since the drain began.
    """
    state = _LifecycleState(barrier, dict(queues or {}), dict(work or {}), persistence)
    router = APIRouter()

    def forbidden() -> JSONResponse:
        return JSONResponse({"error": "loopback_required"}, status_code=403)

    @router.get(f"{LIFECYCLE_PREFIX}/status")
    async def status(request: Request) -> JSONResponse:
        if not _loopback(request):
            return forbidden()
        return JSONResponse(state._snapshot(), headers={"Cache-Control": "no-store"})

    @router.post(LIFECYCLE_PREFIX + "/{action}")
    async def command(action: str, request: Request) -> JSONResponse:
        if not _loopback(request):
            return forbidden()
        try:
            body = json.loads(await request.body() or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "invalid_control_request"}, status_code=400)
        try:
            result = state._command(action, body.get("owner"), body.get("boot"))
        except _ControlError as exc:
            return JSONResponse({"error": exc.args[0]}, status_code=exc.args[1] if len(exc.args) > 1 else 409)
        except LeaseRejectedError:
            return JSONResponse({"error": "owned_by_another_update"}, status_code=409)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    return router


class WorkerGenerationMiddleware:
    """Fence requests to the worker generation chosen by the frontdoor and label responses with it.

    A request carrying ``X-UCP-Expected-Worker`` for another generation, any
    request to a sealed worker, and an unfenced request to a draining worker
    receive 503 with ``Retry-After``. ``/__lifecycle`` and ``/health`` stay
    reachable while draining or sealed so release control can observe them.
    """

    def __init__(self, app: ASGIApp, barrier: AdmissionBarrier) -> None:
        self._app = app
        self._barrier = barrier

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        snap = self._barrier.snapshot()
        generation = snap.worker_generation.encode()
        expected = next((value for key, value in scope.get("headers", []) if key.lower() == EXPECTED_HEADER), None)
        path = scope.get("path", "")
        exempt = path == "/health" or path == LIFECYCLE_PREFIX or path.startswith(LIFECYCLE_PREFIX + "/")
        code = None
        if expected is not None and expected != generation:
            code = "worker_generation_mismatch"
        elif not exempt and snap.state == "sealed":
            code = "worker_sealed"
        elif not exempt and snap.state == "draining" and expected is None:
            code = "worker_draining"
        if code is not None:
            body = json.dumps({"type": "error", "error": {"type": "service_unavailable", "code": code}}).encode()
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"retry-after", b"5")]})
            await send({"type": "http.response.body", "body": body})
            return

        async def labelled(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (GENERATION_HEADER, generation)]}
            await send(message)

        await self._app(scope, receive, labelled)
