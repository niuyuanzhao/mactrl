"""Shared fakes for the Wave 8 gateway routing tests (no network, no live services)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
from mpcore.credentials import CredentialBroker

from mpgateway.__main__ import build_runtime_app
from mpgateway.executor import UpstreamResponse

BASE = "http://upstream.invalid/v1"

ROUTES = """\
search:
  route: lookup
cache:
  enabled: true
  key_prefix: tst
vision:
  preprocess_provider: gemini
  preprocess_model: seer/vision-lite(low)
  preprocess_max_tokens: 512
  cache:
    enabled: true
    prompt_version: v1
premium_routes: [main]
routes:
  main:
    - upstream: claude-api/alpha-1
      provider: anthropic
      image: true
      efforts: {low: low, medium: medium, high: high, xhigh: xhigh, max: max}
    - upstream: seer/beta-2
      provider: gemini
      image: true
      efforts: {low: 1024, medium: 8192, high: 64000, xhigh: 64000, max: 64000}
    - upstream: codex/gamma-3
      provider: openai
      image: false
  backup:
    - upstream: claude/delta-4
      provider: anthropic
      efforts: {low: low, medium: medium, high: max, xhigh: max, max: max}
    - upstream: codex/gamma-3
      provider: openai
  lookup:
    - upstream: codex/gamma-3
      provider: openai
    - upstream: claude/delta-4
      provider: anthropic
fallbacks:
  main: [backup]
aliases:
  old-main: main
direct:
  plain-direct:
    upstream: opencode/epsilon-5(low)
    provider: openai
    image: false
"""


def sse(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    return b"".join(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode() for name, data in events)


def chat_sse(text: str = "ok", *, usage: dict[str, int] | None = None) -> bytes:
    chunks = [
        {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": text}}]},
        {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "c1", "object": "chat.completion.chunk", "choices": [],
         "usage": usage or {"prompt_tokens": 12, "completion_tokens": 2}},
    ]
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"


def message_events(*blocks: dict[str, Any], stop: str = "end_turn", usage: dict[str, int] | None = None,
                   stop_details: dict[str, Any] | None = None) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "upstream", "content": [],
        "usage": usage or {"input_tokens": 20}}})]
    for index, block in enumerate(blocks):
        kind = block["type"]
        start = {"type": kind, **({"text": ""} if kind == "text" else {})}
        if kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
        elif kind in ("tool_use", "redacted_thinking", "fallback"):
            start = {k: v for k, v in block.items() if k != "input"} | ({"input": {}} if kind == "tool_use" else {})
        events.append(("content_block_start", {"type": "content_block_start", "index": index, "content_block": start}))
        if kind == "text":
            events.append(("content_block_delta", {"type": "content_block_delta", "index": index,
                                                   "delta": {"type": "text_delta", "text": block["text"]}}))
        elif kind == "thinking":
            events.append(("content_block_delta", {"type": "content_block_delta", "index": index,
                                                   "delta": {"type": "thinking_delta", "thinking": block["thinking"]}}))
            if block.get("signature"):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": index,
                                                       "delta": {"type": "signature_delta",
                                                                 "signature": block["signature"]}}))
        elif kind == "tool_use":
            events.append(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": {
                "type": "input_json_delta", "partial_json": json.dumps(block.get("input", {}))}}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    delta: dict[str, Any] = {"stop_reason": stop}
    if stop_details is not None:
        delta["stop_details"] = stop_details
    events.append(("message_delta", {"type": "message_delta", "delta": delta, "usage": {"output_tokens": 4}}))
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def error_body(status_type: str, message: str, **extra: Any) -> bytes:
    return json.dumps({"type": "error", "error": {"type": status_type, "message": message, **extra}}).encode()


Reply = tuple[int, bytes] | Callable[[Any], tuple[int, bytes]] | Callable[[Any], AsyncIterator[bytes]]


class FakeTransport:
    """Scripted upstream: each call pops one reply ``(status, body)``; SSE bodies stream in one chunk."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[Any] = []
        self.timeouts: list[float | None] = []
        self.json_replies: list[tuple[int, bytes]] = []
        self.closed = 0

    async def send_stream(self, req: Any, timeout: float | None) -> UpstreamResponse:
        self.calls.append(req)
        self.timeouts.append(timeout)
        if not self.replies:
            raise AssertionError(f"unexpected upstream call to {req.url}")
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(req)
        if hasattr(reply, "__aiter__"):
            return UpstreamResponse(200, {"content-type": "text/event-stream"}, stream=self._track(reply))
        status, body = reply
        if status != 200:
            return UpstreamResponse(status, {"content-type": "application/json"}, body=body)

        async def one() -> AsyncIterator[bytes]:
            yield body

        return UpstreamResponse(200, {"content-type": "text/event-stream"}, stream=self._track(one()))

    async def _track(self, source: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        try:
            async for chunk in source:
                yield chunk
        finally:
            self.closed += 1

    async def send_json(self, req: Any, timeout: float | None) -> UpstreamResponse:
        self.calls.append(req)
        status, body = self.json_replies.pop(0)
        return UpstreamResponse(status, {"content-type": "application/json"}, body=body)

    async def aclose(self) -> None:
        return None


def build(tmp_path: Path, transport: FakeTransport, *, routes: str = ROUTES, **options: Any) -> Any:
    routes_path = tmp_path / "routes.yaml"
    routes_path.write_text(routes)
    app = build_runtime_app(
        routes_path, upstream_base_url=BASE, upstream_key_env="UPSTREAM_KEY", data_dir=tmp_path / "data",
        credential_broker=CredentialBroker(env={"UPSTREAM_KEY": "fixture-key"}), admin_token_env=None, **options,
    )
    app.state.runner.transport = transport
    return app


def client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test")


def prompt(model: str = "main", **extra: Any) -> dict[str, Any]:
    return {"model": model, "max_tokens": 64, "messages": [{"role": "user", "content": "hello"}], **extra}
