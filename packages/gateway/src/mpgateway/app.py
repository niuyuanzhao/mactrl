"""ASGI bindings for routed inference, operator views, and fenced rollout administration."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
from collections.abc import AsyncIterator, Iterable, Mapping
from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from mpcore.credentials import SecretValue
from mpcore.http_guard import check_fetch_metadata, error_envelope
from mpcore.lease import LeaseRejectedError
from mpcore.resource import ResourceError
from mpcore.watch import SseParser
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from .admission import AdmissionBarrier
from .config import GatewayConfigLoader
from .dialects import anthropic_to_chat_completion, anthropic_to_responses, chat_request_to_anthropic, \
    responses_request_to_anthropic
from .integrity import LoneSurrogateMiddleware
from .responses import RouteOutcome, chat_completion_sse, error_sse, responses_sse
from .routing import InboundRequest, RouteRunner
from .shaping import REQUEST_CLASS_HEADER, has_server_review, header_value
from .telemetry import BoundedTelemetrySink, DeliveryTelemetryMiddleware

_SSE_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no", "Content-Encoding": "identity"}
_DIALECT_PATHS = {"anthropic": "/v1/messages", "openai": "/v1/chat/completions", "responses": "/v1/responses"}


class _BarrierCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    owner: str = Field(min_length=1, max_length=256)
    generation: int | None = Field(default=None, ge=1)


class _DisconnectedResponse(Response):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except (OSError, ClientDisconnect):
            return


async def _noting_reviews(stream: AsyncIterator[bytes], reviews: Any) -> AsyncIterator[bytes]:
    """Pass the reply through unchanged; tell ``reviews`` of each call and each verdict before the client sees them."""
    parser: SseParser | None = SseParser(max_frame_bytes=16 * 1024 * 1024)
    calls: list[str] = []
    try:
        async for chunk in stream:
            try:
                for event in parser.feed(chunk) if parser is not None else ():
                    if '"tool_use"' in event.data:
                        block = json.loads(event.data).get("content_block") or {}
                        if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                            calls.append(block["id"])
                            reviews.await_review(block["id"])
                    if '"safeguard_results"' in event.data:
                        reviews.note_reviews((json.loads(event.data).get("delta") or {}).get("safeguard_results"))
            except (ValueError, AttributeError, RecursionError):
                parser = None  # unreadable: the calls stay unknown and get the independent review
            yield chunk
    finally:
        reviews.settle_reviews(calls)


class _LeasedStream(StreamingResponse):
    """Stream response that releases its admission lease when the body ends or the client leaves."""

    def __init__(self, stream: AsyncIterator[bytes], barrier: AdmissionBarrier, lease_id: str,
                 headers: Mapping[str, str] | None = None, reviews: Any = None) -> None:
        delivered = stream if reviews is None else _noting_reviews(stream, reviews)
        super().__init__(delivered, media_type="text/event-stream", headers={**_SSE_HEADERS, **dict(headers or {})})
        self._sources = (stream,) if delivered is stream else (delivered, stream)
        self._barrier = barrier
        self._lease_id = lease_id

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with anyio.create_task_group() as tasks:
                async def watch_disconnect() -> None:
                    await self.listen_for_disconnect(receive)
                    tasks.cancel_scope.cancel()

                tasks.start_soon(watch_disconnect)
                try:
                    await self.stream_response(send)
                except OSError as exc:
                    raise ClientDisconnect() from exc
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            self._barrier.release(self._lease_id, cleanup_pending=True)
            try:
                for source in self._sources:
                    close = getattr(source, "aclose", None)
                    if close is not None:
                        with anyio.CancelScope(shield=True):
                            await close()
            finally:
                self._barrier.finish_cleanup(self._lease_id)


_CLIENT_GONE = object()


async def _client_disconnected(receive: Receive) -> None:
    """Return once the client has gone (the request body was already read)."""
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return


async def _run_unless_client_leaves(run: Any, receive: Receive) -> Any:
    """Await the route run, cancelling it when the client disconnects before a response exists.

    Without this, a client that gives up while the upstream is still thinking leaves the attempt
    (and its channel slot) running until the upstream answers or times out. Returns the finished
    run task, or ``_CLIENT_GONE`` after the run was cancelled.
    """
    run_task = asyncio.ensure_future(run)
    gone_task = asyncio.ensure_future(_client_disconnected(receive))
    try:
        done, _ = await asyncio.wait({run_task, gone_task}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        run_task.cancel()
        gone_task.cancel()
        raise
    gone_task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await gone_task
    if run_task in done:
        return run_task
    run_task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await run_task
    return _CLIENT_GONE


async def _iterate(frames: Iterable[bytes]) -> AsyncIterator[bytes]:
    for frame in frames:
        yield frame


def _reject_json_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant")


def _error(status: int, code: str, message: str, *, anthropic: bool = False) -> JSONResponse:
    if anthropic:
        return JSONResponse({"type": "error", "error": {"type": code, "message": message}}, status_code=status)
    return JSONResponse(error_envelope(status, code, message), status_code=status)


def _request_class(headers: Mapping[str, str]) -> str:
    return (header_value(headers, REQUEST_CLASS_HEADER) or "").strip().lower() or "none"


def _is_pure_claude_server_review(
    config_loader: GatewayConfigLoader, model: str, body: Mapping[str, Any], headers: Mapping[str, str],
) -> bool:
    """True when ``body`` carries official server review and every candidate on ``model`` is OAuth ``claude``."""
    if not has_server_review(body, headers):
        return False
    try:
        table = config_loader.table()
        ordered = table.ordered(model, lambda _: False)
    except (ResourceError, ValueError):
        return False
    if not ordered:
        return False
    specs = [table.candidate_spec(rname, cand) for rname, cand in ordered]
    return all(spec is not None and spec.channel == "claude" for spec in specs)


def outcome_response(outcome: RouteOutcome, dialect: str, client_stream: bool, *,
                     stream_factory: Any = None) -> tuple[Response, bool]:
    """Render a route outcome in the client dialect; returns ``(response, streams)``."""
    path = _DIALECT_PATHS[dialect]

    def streaming(body: AsyncIterator[bytes], headers: Mapping[str, str]) -> Response:
        if stream_factory is not None:
            return stream_factory(body, headers)
        return StreamingResponse(body, media_type="text/event-stream", headers={**_SSE_HEADERS, **dict(headers)})

    if outcome.stream is not None:
        return streaming(outcome.stream, outcome.headers), True
    if outcome.kind == "passthrough":
        return JSONResponse(outcome.body, status_code=outcome.status, headers=outcome.headers), False
    if dialect != "anthropic" and outcome.kind == "success" and isinstance(outcome.body, Mapping):
        route = outcome.body.get("_route") if isinstance(outcome.body.get("_route"), Mapping) else {}
        model = str(route.get("requested_model") or outcome.body.get("model") or "")
        converted = (anthropic_to_chat_completion(outcome.body, model=model) if dialect == "openai"
                     else anthropic_to_responses(outcome.body, model=model))
        converted["_route"] = dict(route)
        if client_stream:
            frames = chat_completion_sse(converted) if dialect == "openai" else responses_sse(converted)
            return streaming(_iterate(frames), outcome.headers), True
        return JSONResponse(converted, status_code=200, headers=outcome.headers), False
    if outcome.sse is not None:
        frames = outcome.sse if dialect == "anthropic" else error_sse(outcome.body, path)
        return streaming(_iterate(frames), outcome.headers), True
    return JSONResponse(outcome.body, status_code=outcome.status, headers=outcome.headers), False


async def run_subrequest(
    runner: RouteRunner, route: str, payload: dict[str, Any], headers: Mapping[str, str], dialect: str, *,
    automode_protocol: str | None = None, automode_deadline: float | None = None,
    internal_classifier: bool = False, offload_handoff: bool = False, request_class: str | None = None,
    retrim: Any = None, original_bytes: int | None = None, delivery: Any = None,
    default_path: str = "/v1/messages",
) -> Response:
    """Run an internal routed subrequest (offload handoff or auto-mode classifier) without a second lease."""
    raw_cls = _request_class(headers)
    eff_cls = request_class or (
        "internal_classifier" if internal_classifier else "offload_handoff" if offload_handoff else raw_cls
    )
    sub_stream = bool(payload.get("stream"))
    inbound = InboundRequest(
        path=_DIALECT_PATHS.get(dialect, default_path), payload=payload, headers=headers,
        body_bytes=len(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
        client_model=str(payload.get("model") or route), routing_model=route, stream=sub_stream,
        request_class=eff_cls, raw_request_class=raw_cls, internal_classifier=internal_classifier,
        automode_protocol=automode_protocol, automode_deadline=automode_deadline,
        offload_retrim=retrim, original_bytes=original_bytes, delivery=delivery if offload_handoff else None,
    )
    resp, _ = outcome_response(await runner.run(inbound), dialect, sub_stream)
    return resp


def create_gateway_app(
    config_loader: GatewayConfigLoader, *, runner: RouteRunner, barrier: AdmissionBarrier,
    telemetry: BoundedTelemetrySink, admin_token: SecretValue | None = None, max_body_bytes: int = 64 * 1024 * 1024,
    plugins: Any = None, routers: Iterable[APIRouter] = (), offload_wiring: Any = None,
) -> FastAPI:
    """Build the gateway ASGI app over a route runner, admission barrier and optional extra routers."""
    app = FastAPI()
    app.add_middleware(LoneSurrogateMiddleware, max_body_bytes=max_body_bytes)
    app.add_middleware(DeliveryTelemetryMiddleware, sink=telemetry)
    for router in routers:
        app.include_router(router)

    async def authorize(request: Request) -> None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "Bearer authorization is required.", headers={"WWW-Authenticate": "Bearer"})
        expected = admin_token.reveal() if admin_token is not None else ""
        if not expected or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(403, "Invalid admin authorization.")
        ingress = check_fetch_metadata(request.method, request.headers, allow_missing_non_browser=True)
        if not ingress.allowed:
            raise HTTPException(ingress.status_code, "Invalid admin request source.")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, __: RequestValidationError) -> JSONResponse:
        is_messages = request.url.path == "/v1/messages"
        return _error(422, "invalid_request_error" if is_messages else "invalid_request",
                      "Request parameters do not match the API schema.", anthropic=is_messages)

    def render(outcome: RouteOutcome, dialect: str, client_stream: bool, lease_id: str,
               reviews: Any = None) -> tuple[Response, bool]:
        if reviews is not None and isinstance(outcome.body, Mapping):
            reviews.note_reviews(outcome.body.get("safeguard_results"))
        return outcome_response(outcome, dialect, client_stream, stream_factory=lambda body, headers: _LeasedStream(
            body, barrier, lease_id, headers, reviews))

    async def inference(request: Request, dialect: str) -> Response:
        is_anthropic = dialect == "anthropic"
        lease = barrier.try_enter(request.url.path)
        if lease is None:
            return _error(503, "admission_unavailable", "Gateway is not accepting requests.", anthropic=is_anthropic)
        handed_off = False
        try:
            try:
                raw = await request.body()
                payload: Any = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_json_constant)
            except ClientDisconnect:
                return _DisconnectedResponse(status_code=499)
            except (ValueError, RecursionError):
                return _error(400, "invalid_request_error" if is_anthropic else "invalid_json",
                              "Expected a UTF-8 JSON object.", anthropic=is_anthropic)
            if not isinstance(payload, dict) or not runner.executor.accepts_payload(payload):
                return _error(400, "invalid_request_error" if is_anthropic else "invalid_json",
                              "Expected a JSON object within the nesting limit.", anthropic=is_anthropic)
            model = payload.get("model")
            stream = payload.get("stream", False)
            if not isinstance(model, str) or not model or type(stream) is not bool:
                return _error(400, "invalid_request_error" if is_anthropic else "invalid_request",
                              "Expected a model name and a Boolean stream flag.", anthropic=is_anthropic)
            body = payload if is_anthropic else (
                chat_request_to_anthropic(payload) if dialect == "openai" else responses_request_to_anthropic(payload))
            subscription_review = (
                is_anthropic and _is_pure_claude_server_review(config_loader, model, body, request.headers)
            )
            reviews = plugins if (is_anthropic and hasattr(plugins, "note_reviews")
                                  and has_server_review(body, request.headers)) else None
            intercept = getattr(plugins, "intercept", None)
            if callable(intercept) and is_anthropic:
                if subscription_review:
                    identify_automode = getattr(plugins, "intercept_automode", None)
                    if callable(identify_automode):
                        result = await identify_automode(payload=body, headers=request.headers, dialect=dialect,
                                                         path=request.url.path)
                    else:
                        try:
                            result = await intercept(payload=body, headers=request.headers, dialect=dialect,
                                                     path=request.url.path, skip_harness=True)
                        except TypeError:
                            result = None
                else:
                    result = await intercept(payload=body, headers=request.headers, dialect=dialect,
                                             path=request.url.path)
                if result is not None:
                    return result if isinstance(result, Response) else JSONResponse(result)
            observe_main = getattr(plugins, "observe_main", None)
            if callable(observe_main) and is_anthropic:
                await run_in_threadpool(lambda: observe_main(model, payload=body, headers=request.headers))
            delivery = request.scope.get("mpgateway.delivery")
            if offload_wiring is not None and is_anthropic:
                if subscription_review:
                    preflight = getattr(offload_wiring, "compaction_preflight", None)
                    if callable(preflight):
                        compact = preflight(body, request.headers, len(raw))
                        if compact is not None:
                            return compact
                else:
                    async def _dispatch_offload(route_name: str, sub_payload: dict[str, Any],
                                                sub_headers: Mapping[str, str], sub_dialect: str, **opts: Any) -> Response:
                        return await run_subrequest(runner, route_name, sub_payload, sub_headers, sub_dialect,
                                                    delivery=delivery, **opts)

                    handled = await offload_wiring.handle(
                        payload=body, headers=request.headers, body_bytes=len(raw),
                        run_route=_dispatch_offload, is_disconnected=request.is_disconnected,
                    )
                    if handled is not None:
                        if delivery is not None and not delivery.route:
                            delivery.route = model
                        if isinstance(handled, StreamingResponse):
                            body_iter = handled.body_iterator
                            handed_off = True
                            return _LeasedStream(body_iter, barrier, lease.lease_id, handled.headers, reviews)
                        return handled
            routing_model = model
            meta: dict[str, Any] = {}
            if plugins is not None and is_anthropic:
                try:
                    routing_model, plan = await run_in_threadpool(
                        lambda: plugins.resolve_route_name(model, payload=body, headers=request.headers, dialect=dialect))
                except ResourceError:
                    return _error(503, "policy_unavailable", "Gateway routing policy is unavailable.",
                                  anthropic=is_anthropic)
                except ValueError:
                    return _error(400, "invalid_request_error", "Route name does not match the routing policy.",
                                  anthropic=is_anthropic)
                plan_meta = getattr(plan, "log_metadata", None)
                if isinstance(plan_meta, Mapping):
                    meta.update(plan_meta)
            request_class = _request_class(request.headers)
            if delivery is not None:
                delivery.route = routing_model
            inbound = InboundRequest(
                path=_DIALECT_PATHS[dialect], payload=body, headers=request.headers, body_bytes=len(raw),
                client_model=model, routing_model=routing_model, stream=stream, request_class=request_class,
                raw_request_class=request_class, subscription_review_route=subscription_review,
                log_metadata=meta, client_dialect=dialect, client_payload=payload, delivery=delivery,
            )
            outcome_or_none = await _run_unless_client_leaves(runner.run(inbound), request.receive)
            if outcome_or_none is _CLIENT_GONE:
                return Response(status_code=499)
            try:
                outcome = outcome_or_none.result()
            except ResourceError:
                return _error(503, "config_unavailable", "Gateway configuration is unavailable.",
                              anthropic=is_anthropic)
            response, handed_off = render(outcome, dialect, stream, lease.lease_id, reviews)
            return response
        finally:
            if not handed_off:
                barrier.release(lease.lease_id)

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        return await inference(request, "anthropic")

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        return await inference(request, "openai")

    @app.post("/v1/responses")
    async def responses(request: Request) -> Response:
        return await inference(request, "responses")

    @app.post("/v1/messages/count_tokens")
    async def count_tokens(request: Request) -> Response:
        lease = barrier.try_enter(request.url.path)
        if lease is None:
            return _error(503, "admission_unavailable", "Gateway is not accepting requests.", anthropic=True)
        try:
            raw = await request.body()
            try:
                payload = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                return _error(400, "invalid_request_error", "Expected a UTF-8 JSON object.", anthropic=True)
            if not isinstance(payload, dict):
                return _error(400, "invalid_request_error", "Expected a JSON object.", anthropic=True)
            try:
                upstream = await runner.forward_upstream("POST", "/v1/messages/count_tokens", request.headers, raw)
            except ResourceError:
                return _error(503, "config_unavailable", "Gateway configuration is unavailable.", anthropic=True)
            except PermissionError:
                return _error(502, "upstream_egress_denied", "Upstream token counter is unreachable.", anthropic=True)
            except Exception:
                return _error(502, "upstream_error", "Upstream token counter failed.", anthropic=True)
            if upstream is not None:
                media = str(upstream.headers.get("content-type", "application/json")).split(";")[0]
                return Response(upstream.body, status_code=upstream.status_code, media_type=media)
            try:
                tokens = await runner.count_request_tokens(payload)
            except ResourceError:
                return _error(503, "config_unavailable", "Gateway configuration is unavailable.", anthropic=True)
            if tokens is None:
                return _error(503, "count_unavailable", "Token counting is unavailable.", anthropic=True)
            return JSONResponse({"input_tokens": tokens})
        finally:
            barrier.release(lease.lease_id)

    @app.get("/health")
    async def health() -> dict:
        snapshot = barrier.snapshot()
        return {"status": "ok", "state": snapshot.state, "worker_generation": snapshot.worker_generation}

    @app.get("/admin/status")
    async def status() -> dict:
        try:
            config_status = (await run_in_threadpool(config_loader.load)).status
        except ResourceError:
            config_status = "unavailable"
        return {"barrier": barrier.snapshot(), "cooldowns": runner.health.cooldowns(),
                "channel_breakers": runner.health.channel_breakers(), "telemetry": telemetry.stats(),
                "config_status": config_status, "config_degraded": config_status == "last_good_degraded"}

    @app.get("/admin/perf")
    async def perf(group_by: str = "route", limit: Annotated[int, Query(ge=0, le=1024)] = 100) -> dict:
        try:
            summary = telemetry.summarize(group_by=group_by, limit=limit)
        except ValueError as exc:
            raise HTTPException(422, "Unsupported telemetry group.") from exc
        return {"summary": summary, "stats": telemetry.stats()}

    @app.post("/admin/barrier/{action}", dependencies=[Depends(authorize)])
    async def control_barrier(action: Literal["drain", "seal", "resume"], command: _BarrierCommand) -> dict:
        try:
            if action == "drain":
                if command.generation is not None:
                    raise HTTPException(422, "Drain acquires a new generation; do not supply an old fence.")
                _, snapshot = barrier.begin_drain(command.owner)
            else:
                if command.generation is None:
                    raise HTTPException(422, "The rollout generation is required.")
                transition = barrier.seal if action == "seal" else barrier.resume
                snapshot = transition(command.owner, command.generation)
        except LeaseRejectedError as exc:
            raise HTTPException(409, "Rollout fence rejected.") from exc
        except RuntimeError as exc:
            raise HTTPException(409, "Worker is not drained.") from exc
        return snapshot.model_dump()

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
    async def fallback(path: str, request: Request) -> Response:
        if path.startswith("__"):
            return JSONResponse({"error": "not_found"}, status_code=404)
        lease = barrier.try_enter(f"/{path}")
        if lease is None:
            return _error(503, "admission_unavailable", "Gateway is not accepting requests.")
        try:
            body = await request.body()
            query = f"?{request.url.query}" if request.url.query else ""
            upstream = await runner.forward_upstream(request.method, f"{path}{query}", request.headers, body)
            if upstream is None:
                return JSONResponse({"error": "not_found"}, status_code=404)
            media = str(upstream.headers.get("content-type", "application/octet-stream")).split(";")[0]
            return Response(upstream.body, status_code=upstream.status_code, media_type=media)
        except ResourceError:
            return _error(503, "config_unavailable", "Gateway configuration is unavailable.")
        except PermissionError:
            return _error(502, "upstream_egress_denied", "Upstream proxy target denied.")
        except Exception:
            return _error(502, "upstream_error", "Upstream proxy request failed.")
        finally:
            barrier.release(lease.lease_id)

    return app
