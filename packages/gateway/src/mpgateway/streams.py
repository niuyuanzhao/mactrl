"""Stream admission helpers: per-source concurrency, pre-commit peeking, and local token estimates."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .executor import AnthropicEvent, CandidateFailure, CandidateStream, is_preamble
from .failures import UpstreamFailure, local
from .shaping import REASONING_REFUSAL_CODE, is_reasoning_refusal_delta


class SourceGate:
    """Non-blocking per-source concurrency limit (AI Studio queues requests FIFO upstream)."""

    def __init__(self, limits: Mapping[str, int]) -> None:
        self._limits = {k: max(0, int(v)) for k, v in limits.items()}
        self._inflight: dict[str, int] = {}
        self.total_acquired: dict[str, int] = {}
        self.total_rejected_busy: dict[str, int] = {}
        self.total_queue_timeouts: dict[str, int] = {}

    def busy(self, source: str) -> str | None:
        """``<source>_busy`` when the source is at its limit."""
        limit = self._limits.get(source, 0)
        if limit > 0 and self._inflight.get(source, 0) >= limit:
            self.total_rejected_busy[source] = self.total_rejected_busy.get(source, 0) + 1
            return f"{source}_busy"
        return None

    def acquire(self, source: str) -> bool:
        """Take a slot (always succeeds for unlimited sources)."""
        limit = self._limits.get(source, 0)
        if limit <= 0:
            return True
        if self._inflight.get(source, 0) >= limit:
            self.total_rejected_busy[source] = self.total_rejected_busy.get(source, 0) + 1
            return False
        self._inflight[source] = self._inflight.get(source, 0) + 1
        self.total_acquired[source] = self.total_acquired.get(source, 0) + 1
        return True

    def release(self, source: str) -> None:
        """Return a slot taken by ``acquire``."""
        if self._limits.get(source, 0) <= 0:
            return
        current = self._inflight.get(source, 0)
        if current <= 1:
            self._inflight.pop(source, None)
        else:
            self._inflight[source] = current - 1

    def note_queue_timeout(self, source: str) -> None:
        """Count a pre-content queue timeout."""
        self.total_queue_timeouts[source] = self.total_queue_timeouts.get(source, 0) + 1

    def status(self, first_content_seconds: float) -> dict[str, Any]:
        """Limits and counters for operator views."""
        return {"aistudio_max_inflight": self._limits.get("aistudio", 0),
                "aistudio_first_content_seconds": max(0.0, first_content_seconds),
                "inflight": dict(self._inflight), "total_acquired": dict(self.total_acquired),
                "total_rejected_busy": dict(self.total_rejected_busy),
                "total_queue_timeouts": dict(self.total_queue_timeouts)}


def estimate_tokens(payload: Mapping[str, Any]) -> int | None:
    """Token estimate with the ``o200k_base`` encoding over every text, tool and system field."""
    try:
        import tiktoken  # noqa: PLC0415 - optional dependency
        encoding = tiktoken.get_encoding("o200k_base")
    except Exception:
        return None
    parts: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, Mapping):
            for key, item in value.items():
                if key in ("data", "signature") and isinstance(item, str):
                    continue
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(payload.get("system"))
    walk(payload.get("messages"))
    if payload.get("tools"):
        parts.append(json.dumps(payload["tools"], ensure_ascii=False))
    return sum(len(encoding.encode(text, disallowed_special=())) for text in parts)


@dataclass
class _Peek:
    prefix: list[AnthropicEvent]
    pending: asyncio.Future | None = None
    failure: UpstreamFailure | None = None
    complete: bool = False


_CONTENT_BLOCK_TYPES = frozenset({
    "text", "thinking", "redacted_thinking", "tool_use", "server_tool_use", "web_search_tool_result",
    "web_fetch_tool_result", "mcp_tool_use", "mcp_tool_result", "fallback", "text_delta", "thinking_delta",
    "signature_delta", "input_json_delta", "citations_delta",
})


def _content_event(event: AnthropicEvent) -> bool:
    kind = event.data.get("type") or event.name
    if kind in ("message_delta", "message_stop", "error"):
        return True
    if kind in ("content_block_start", "content_block_delta"):
        block = event.data.get("content_block") or event.data.get("delta") or {}
        return isinstance(block, Mapping) and block.get("type") in _CONTENT_BLOCK_TYPES
    return False


async def _settle(future: asyncio.Future) -> None:
    if not future.done():
        future.cancel()
    await asyncio.gather(future, return_exceptions=True)


async def peek_until_commit(stream: CandidateStream, *, peek_seconds: float, peek_bytes: int,
                            content_deadline: float | None = None, detect_refusal: bool = False,
                            require_text: bool = False) -> _Peek:
    """Read events until the first non-preamble event (or the peek window/bytes run out).

    Failures before that point (error event, dead stream, idle timeout, pre-content
    refusal, missing text when thinking is disabled) are returned so the caller can
    fail over; afterwards the stream is committed to the client.
    """
    loop = asyncio.get_running_loop()
    require_content = content_deadline is not None
    deadline = content_deadline if content_deadline is not None else loop.time() + peek_seconds
    prefix: list[AnthropicEvent] = []
    held = 0
    saw_block = False
    saw_text = False
    while held < peek_bytes:
        remaining = deadline - loop.time()
        if remaining <= 0:
            if require_content:
                return _Peek(prefix, failure=local("queue_timeout", phase="pre_stream",
                                                   message="queue_timeout before first content event"))
            return _Peek(prefix)
        pending = asyncio.ensure_future(stream.__anext__())
        try:
            done, _ = await asyncio.wait({pending}, timeout=remaining)
        except BaseException:
            await _settle(pending)
            raise
        if not done:
            if require_content:
                await _settle(pending)
                return _Peek(prefix, failure=local("queue_timeout", phase="pre_stream",
                                                   message="queue_timeout waiting for first content event"))
            return _Peek(prefix, pending=pending)
        try:
            event = pending.result()
        except StopAsyncIteration:
            if require_text and not saw_text:
                return _Peek(prefix, failure=local("empty_text_response", status=200, phase="pre_stream"))
            return _Peek(prefix, complete=True)
        except CandidateFailure as exc:
            return _Peek(prefix, failure=exc.failure.at("pre_stream"))
        prefix.append(event)
        held += len(event.frame)
        kind = event.data.get("type") or event.name
        if detect_refusal:
            if kind in ("content_block_start", "content_block_delta"):
                saw_block = True
            elif not saw_block and is_reasoning_refusal_delta(event.data):
                return _Peek(prefix, failure=local(REASONING_REFUSAL_CODE, status=200, phase="pre_stream"))
        if require_text:
            if is_preamble(event) or kind == "content_block_stop":
                continue
            if kind == "content_block_start":
                block = event.data.get("content_block") or {}
                if block.get("type") in ("thinking", "redacted_thinking"):
                    continue
                if block.get("type") == "text":
                    if str(block.get("text") or "").strip():
                        return _Peek(prefix)
                    continue
                return _Peek(prefix)
            if kind == "content_block_delta":
                delta = event.data.get("delta") or {}
                if delta.get("type") in ("thinking_delta", "signature_delta"):
                    continue
                if delta.get("type") == "text_delta":
                    if str(delta.get("text") or "").strip():
                        saw_text = True
                        return _Peek(prefix)
                    continue
                return _Peek(prefix)
            if kind in ("message_delta", "message_stop"):
                if not saw_text:
                    return _Peek(prefix, failure=local("empty_text_response", status=200, phase="pre_stream"))
                return _Peek(prefix)
            return _Peek(prefix)
        if require_content:
            if _content_event(event):
                return _Peek(prefix)
            continue
        if is_preamble(event):
            continue
        return _Peek(prefix)
    if require_text and not saw_text:
        return _Peek(prefix, failure=local("empty_text_response", status=200, phase="pre_stream"))
    if require_content:
        return _Peek(prefix, failure=local("queue_timeout", phase="pre_stream",
                                           message="preamble_bytes_exceeded_without_content"))
    return _Peek(prefix)
