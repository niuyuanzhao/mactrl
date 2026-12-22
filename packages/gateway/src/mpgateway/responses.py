"""Client-facing renderings: route errors, too-long signals, and SSE replays of final answers.

Route-level error responses carry ``x-ucp-route-error`` (``too_long``, ``fatal``,
``exhausted``) because a streaming error is HTTP 200 with an SSE error event. A
``too_long`` answer is always HTTP 400 JSON, even for streaming clients, because Claude
Code only compacts on that shape; it also carries the parsed token numbers in
``x-ucp-too-long-tokens`` / ``-limit`` / ``-model``.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from .failures import UpstreamFailure, coerce

ROUTE_ERROR_HEADER = "x-ucp-route-error"
TOO_LONG_TOKENS_HEADER = "x-ucp-too-long-tokens"
TOO_LONG_LIMIT_HEADER = "x-ucp-too-long-limit"
TOO_LONG_MODEL_HEADER = "x-ucp-too-long-model"


@dataclass
class GuardedStream:
    """Own the upstream and channel slot through relay or unstarted close."""

    body: AsyncGenerator[bytes, None]
    close_upstream: Callable[[], Awaitable[None]]
    release: Callable[[], None]
    cancelled: Callable[[], None]
    _started: bool = field(init=False, default=False)
    _closed: bool = field(init=False, default=False)

    def __aiter__(self) -> GuardedStream:
        return self

    async def __anext__(self) -> bytes:
        self._started = True
        return await anext(self.body)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.body.aclose()
        finally:
            # An unstarted generator does not enter its upstream context.
            if not self._started:
                await self._finish(cancelled=True)

    @asynccontextmanager
    async def upstream(self) -> AsyncIterator[None]:
        cancelled = False
        try:
            yield
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            await self._finish(cancelled=cancelled)

    async def _finish(self, *, cancelled: bool) -> None:
        try:
            if cancelled:
                self.cancelled()
        finally:
            try:
                await self.close_upstream()
            finally:
                self.release()


@dataclass
class RouteOutcome:
    """What the route loop produced: a JSON body, a buffered SSE body, or a live SSE stream."""

    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    sse: Iterator[bytes] | None = None
    stream: AsyncIterator[bytes] | None = None
    kind: str = "success"


def _frame(event: str | None, data: Mapping[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {payload}\n\n".encode("utf-8")


def _as_int(value: Any) -> int:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else 0
    except (TypeError, ValueError):
        return 0


def anthropic_sse(message: Mapping[str, Any], *, safeguard_updates: Any = None) -> Iterator[bytes]:
    """Replay a complete Anthropic message as a well-formed Messages SSE stream."""
    usage = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}
    start_usage = dict(usage)
    start_usage.setdefault("output_tokens", 0)
    yield _frame("message_start", {"type": "message_start", "message": {
        "id": message.get("id") or f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant",
        "model": message.get("model"), "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": start_usage,
    }})
    for index, block in enumerate(message.get("content") or []):
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind == "text":
            yield _frame("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": {"type": "text", "text": ""}})
            if block.get("text"):
                yield _frame("content_block_delta", {"type": "content_block_delta", "index": index,
                                                     "delta": {"type": "text_delta", "text": block["text"]}})
            for citation in block.get("citations") or []:
                if isinstance(citation, Mapping):
                    yield _frame("content_block_delta", {"type": "content_block_delta", "index": index,
                                                         "delta": {"type": "citations_delta", "citation": citation}})
        elif kind == "thinking":
            yield _frame("content_block_start", {"type": "content_block_start", "index": index, "content_block": {
                "type": "thinking", "thinking": "", "signature": block.get("signature", "")}})
            thinking = block.get("thinking") or ""
            if thinking and thinking != "<REDACTED>":
                yield _frame("content_block_delta", {"type": "content_block_delta", "index": index,
                                                     "delta": {"type": "thinking_delta", "thinking": thinking}})
            if block.get("signature"):
                yield _frame("content_block_delta", {"type": "content_block_delta", "index": index,
                                                     "delta": {"type": "signature_delta",
                                                               "signature": block["signature"]}})
        elif kind in ("tool_use", "server_tool_use", "mcp_tool_use"):
            start: dict[str, Any] = {"type": kind, "id": block.get("id") or f"toolu_{uuid.uuid4().hex}",
                                     "name": block.get("name"), "input": {}}
            for extra in ("server_name", "caller"):
                if extra in block:
                    start[extra] = block[extra]
            yield _frame("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": start})
            partial = json.dumps(block.get("input") or {}, ensure_ascii=False, separators=(",", ":"))
            yield _frame("content_block_delta", {"type": "content_block_delta", "index": index,
                                                 "delta": {"type": "input_json_delta", "partial_json": partial}})
        else:
            yield _frame("content_block_start", {"type": "content_block_start", "index": index,
                                                 "content_block": dict(block)})
        yield _frame("content_block_stop", {"type": "content_block_stop", "index": index})
    delta_usage: dict[str, Any] = {"output_tokens": _as_int(usage.get("output_tokens"))}
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "server_tool_use",
                "cache_creation"):
        if key in usage:
            value = usage.get(key)
            delta_usage[key] = value if isinstance(value, Mapping) else _as_int(value)
    delta: dict[str, Any] = {"stop_reason": message.get("stop_reason"), "stop_sequence": message.get("stop_sequence")}
    for key in ("stop_details", "container"):
        if key in message:
            delta[key] = message[key]
    if safeguard_updates is not None:
        updates = list(safeguard_updates)
        if "safeguard_results" in message:
            updates.insert(0, message["safeguard_results"])
        for update in updates[:-1]:
            yield _frame("message_delta", {"type": "message_delta", "delta": {"safeguard_results": update}})
        if updates:
            delta["safeguard_results"] = updates[-1]
    yield _frame("message_delta", {"type": "message_delta", "delta": delta, "usage": delta_usage})
    yield _frame("message_stop", {"type": "message_stop"})


def chat_completion_sse(obj: Mapping[str, Any]) -> Iterator[bytes]:
    """Replay a complete Chat Completions object as chunks ending with ``[DONE]``."""
    choices = obj.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], Mapping) else {}
    message = choice.get("message") if isinstance(choice.get("message"), Mapping) else {}
    text = message.get("content") if isinstance(message.get("content"), str) else ""
    base = {"id": obj.get("id", f"chatcmpl_{uuid.uuid4().hex}"), "object": "chat.completion.chunk",
            "created": obj.get("created", int(time.time())), "model": obj.get("model", "")}
    yield _frame(None, {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
    if text:
        yield _frame(None, {**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        calls = [{**call, "index": i} for i, call in enumerate(tool_calls) if isinstance(call, Mapping)]
        yield _frame(None, {**base, "choices": [{"index": 0, "delta": {"tool_calls": calls}, "finish_reason": None}]})
    final: dict[str, Any] = {**base, "choices": [{"index": 0, "delta": {},
                                                  "finish_reason": choice.get("finish_reason") or "stop"}]}
    if isinstance(obj.get("usage"), Mapping):
        final["usage"] = obj["usage"]
    yield _frame(None, final)
    yield b"data: [DONE]\n\n"


def responses_sse(obj: Mapping[str, Any]) -> Iterator[bytes]:
    """Replay a complete Responses object as created/in_progress/item/text/completed events."""
    response = {**obj}
    response.setdefault("object", "response")
    response.setdefault("status", "completed")
    seq = 0

    def event(name: str, data: Mapping[str, Any]) -> bytes:
        nonlocal seq
        seq += 1
        return _frame(name, {"type": name, "sequence_number": seq, **data})

    created = {**response, "status": "in_progress"}
    yield event("response.created", {"response": created})
    yield event("response.in_progress", {"response": created})
    output = response.get("output") if isinstance(response.get("output"), list) else []
    for output_index, item in enumerate(output):
        if not isinstance(item, Mapping):
            continue
        item_id = item.get("id") or f"msg_{uuid.uuid4().hex}"
        if item.get("type") != "message":
            yield event("response.output_item.added", {"output_index": output_index, "item": dict(item)})
            yield event("response.output_item.done", {"output_index": output_index, "item": dict(item)})
            continue
        texts = [c.get("text") for c in item.get("content") or []
                 if isinstance(c, Mapping) and c.get("type") in ("output_text", "text") and isinstance(c.get("text"), str)]
        text = "".join(texts)
        yield event("response.output_item.added", {"output_index": output_index,
                                                   "item": {**item, "id": item_id, "content": []}})
        part = {"type": "output_text", "text": "", "annotations": []}
        where = {"item_id": item_id, "output_index": output_index, "content_index": 0}
        yield event("response.content_part.added", {**where, "part": part})
        if text:
            yield event("response.output_text.delta", {**where, "delta": text})
        yield event("response.output_text.done", {**where, "text": text})
        done_part = {"type": "output_text", "text": text, "annotations": []}
        yield event("response.content_part.done", {**where, "part": done_part})
        yield event("response.output_item.done", {"output_index": output_index,
                                                  "item": {**item, "id": item_id, "content": [done_part]}})
    yield event("response.completed", {"response": {**response, "status": "completed"}})


def error_sse(error_obj: Mapping[str, Any], path: str) -> Iterator[bytes]:
    """Wrap a route error in the client dialect's SSE error form."""
    error = error_obj.get("error") if isinstance(error_obj.get("error"), Mapping) else None
    if path == "/v1/responses":
        message = (error or {}).get("message", "route_exhausted")
        response = {"id": f"resp_{uuid.uuid4().hex}", "object": "response", "status": "failed",
                    "error": error or {"type": "server_error", "message": message}, "output": []}
        yield _frame("response.created", {"type": "response.created", "response": response, "sequence_number": 1})
        yield _frame("response.failed", {"type": "response.failed", "response": response, "sequence_number": 2})
    elif path == "/v1/chat/completions":
        yield _frame(None, {"id": f"chatcmpl_{uuid.uuid4().hex}", "object": "chat.completion.chunk",
                            "created": int(time.time()), "model": "",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
                            "error": error or {"type": "api_error", "message": "Upstream request failed"}})
        yield b"data: [DONE]\n\n"
    else:
        yield _frame("error", {"type": "error",
                               "error": error or {"type": "route_exhausted", "message": "all candidates failed"}})


def fatal_outcome(reason: UpstreamFailure | str, status: int, *, stream: bool, path: str, kind: str = "fatal",
                  too_long_tokens: int | None = None, too_long_limit: int | None = None,
                  too_long_model: str | None = None) -> RouteOutcome:
    """A request-level failure (fatal, permission, refusal or too long) without marking any candidate."""
    status_code = status if status >= 400 else 400
    if isinstance(reason, UpstreamFailure):
        error_obj = reason.public()
        status_code = reason.http_status if reason.http_status >= 400 else status_code
    else:
        error_obj = {"type": "error", "error": {"type": "invalid_request_error", "message": str(reason)}}
    if stream and kind != "too_long":
        return RouteOutcome(status=200, body=error_obj, headers={ROUTE_ERROR_HEADER: kind},
                            sse=error_sse(error_obj, path), kind=kind)
    headers = {ROUTE_ERROR_HEADER: kind}
    if kind == "too_long":
        if isinstance(too_long_tokens, int) and not isinstance(too_long_tokens, bool) and too_long_tokens > 0:
            headers[TOO_LONG_TOKENS_HEADER] = str(too_long_tokens)
        if isinstance(too_long_limit, int) and not isinstance(too_long_limit, bool) and too_long_limit > 0:
            headers[TOO_LONG_LIMIT_HEADER] = str(too_long_limit)
        if isinstance(too_long_model, str) and too_long_model.strip():
            headers[TOO_LONG_MODEL_HEADER] = too_long_model.strip()
    return RouteOutcome(status=status_code, body=error_obj, headers=headers, kind=kind)


def exhausted_outcome(message: str, attempts: list[dict[str, Any]], *, stream: bool, path: str,
                      error_type: str = "route_exhausted") -> RouteOutcome:
    """Every candidate failed or was skipped: 502 JSON, or an SSE error event for streaming clients."""
    error_obj = {"type": "error", "error": {"type": error_type, "message": message, "attempts": attempts}}
    if stream:
        return RouteOutcome(status=200, body=error_obj, headers={ROUTE_ERROR_HEADER: "exhausted"},
                            sse=error_sse(error_obj, path), kind="exhausted")
    return RouteOutcome(status=502, body=error_obj, headers={ROUTE_ERROR_HEADER: "exhausted"}, kind="exhausted")


def failure_details(reason: UpstreamFailure | str) -> Any:
    """The attempt-list serialization of a failure (parsed upstream envelope or the local code)."""
    return reason.public() if isinstance(reason, UpstreamFailure) else str(reason)


def failure_log(reason: UpstreamFailure | str) -> str:
    """Content-free JSON metadata of a failure for attempt trails."""
    return json.dumps(coerce(reason).metadata(), ensure_ascii=False)
