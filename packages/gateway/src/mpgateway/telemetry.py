"""Bounded, content-free proxy observations and the gateway's bounded batch delivery queue."""

from __future__ import annotations

import time
from collections.abc import Iterable
from itertools import islice
from typing import Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mpcore.batch_queue import BoundedBatchQueue

T = TypeVar("T")


class PerfEvent(BaseModel):
    """One request or attempt observation; optional fields mirror the ``ucp_perf.records_v1`` columns."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    event_id: str
    request_id: str
    kind: Literal["request", "attempt"]
    route: str
    candidate: str | None
    model: str | None
    channel: str | None
    role: str = "main"
    status: Literal["success", "error", "cancelled", "partial"]
    http_status: int | None = None
    headers_ms: float | None = None
    first_content_ms: float | None = None
    total_ms: float
    output_tokens: int | None = None
    proxy_observed_tps: float | None = None
    observed_by: Literal["proxy"] = "proxy"
    recorded_at: float
    path: str | None = None
    effort: str | None = None
    mode: str | None = None
    transport: str | None = None
    attempt_no: int | None = None
    attempts: int | None = None
    failures: int | None = None
    first_text_ms: float | None = None
    last_content_ms: float | None = None
    terminal_ms: float | None = None
    client_stream: bool | None = None
    upstream_stream: bool | None = None


_GROUPS = frozenset({"route", "candidate", "model", "channel", "role", "kind", "status"})
_TIMINGS = ("headers_ms", "first_content_ms", "total_ms", "proxy_observed_tps")


def summarize_events(
    events: Iterable[PerfEvent], *, group_by: str = "route", limit: int = 100,
) -> list[dict]:
    if group_by not in _GROUPS:
        raise ValueError("unsupported telemetry group")
    groups: dict[tuple, list[PerfEvent]] = {}
    for event in islice(events, limit):
        groups.setdefault((getattr(event, group_by), event.role, event.kind), []).append(event)
    result = []
    for (group, role, kind), sample in groups.items():
        counts: dict[str, int] = {}
        for event in sample:
            counts[event.status] = counts.get(event.status, 0) + 1
        row = {group_by: group, "role": role, "kind": kind, "count": len(sample),
               "status_counts": counts, "observed_by": "proxy", "as_of": max(e.recorded_at for e in sample)}
        for field in _TIMINGS:
            values = [value for event in sample if (value := getattr(event, field)) is not None]
            row[f"mean_{field}"] = sum(value / len(values) for value in values) if values else None
        result.append(row)
    return result


class BoundedTelemetrySink(BoundedBatchQueue[T]):
    """Single-consumer bounded batch queue with telemetry summarization."""

    def summarize(self, *, group_by: str = "route", limit: int = 100) -> list[dict]:
        return summarize_events(self.recent(limit), group_by=group_by, limit=limit)


class _Delivery:
    route: str | None = None
    event: PerfEvent | None = None
    emitted: bool = False

    def observe(self, record: PerfEvent) -> None:
        self.event = record


class DeliveryTelemetryMiddleware:
    """Publish request observations only after downstream ASGI delivery settles."""

    def __init__(self, app: ASGIApp, sink: BoundedTelemetrySink) -> None:
        self._app = app
        self._sink = sink

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        delivery = _Delivery()
        started = time.monotonic()
        complete = body_sent = send_failed = False
        http_status = None

        async def deliver(message: Message) -> None:
            nonlocal complete, body_sent, send_failed, http_status
            try:
                await send(message)
            except Exception:
                send_failed = True
                raise
            if message["type"] == "http.response.start":
                http_status = message["status"]
            elif message["type"] == "http.response.body":
                body_sent |= bool(message.get("body"))
                complete = not message.get("more_body", False)

        scope["mpgateway.delivery"] = delivery
        try:
            await self._app(scope, receive, deliver)
        finally:
            event = delivery.event
            if event is None and send_failed and delivery.route is not None and not delivery.emitted:
                event = PerfEvent(
                    event_id=uuid4().hex, request_id=uuid4().hex, kind="request", route=delivery.route,
                    candidate=None, model=None, channel=None, status="error", total_ms=0, recorded_at=time.time(),
                )
            if event is not None:
                if send_failed or (not complete and event.status == "success"):
                    event = event.model_copy(update={"status": "partial" if body_sent else "error"})
                elif not complete and body_sent and event.status == "cancelled":
                    event = event.model_copy(update={"status": "partial"})
                self._sink.enqueue(event.model_copy(update={
                    "http_status": http_status, "total_ms": (time.monotonic() - started) * 1000,
                }))
