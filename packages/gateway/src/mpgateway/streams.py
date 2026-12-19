"""Stream admission helpers: per-source concurrency, pre-commit peeking, and local token estimates."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .executor import AnthropicEvent, CandidateFailure, CandidateStream, is_preamble
from .failures import UpstreamFailure, local
from .shaping import REASONING_REFUSAL_CODE, is_reasoning_refusal_delta


_RATE_WINDOW_S = 60.0


class SourceGate:
    """Per-source admission and first-content limits for upstream queues.

    A source may also have a hard cap on admissions per rolling minute. At the cap the source drains:
    new requests are refused at once (so routing falls through to the next candidate) while requests
    already admitted run to completion, and admission resumes as soon as the oldest admission ages out.
    When a busy or draining source was the last usable option, a request can wait for its capacity
    (``wait_for_capacity``, bounded by the source's queue seconds) instead of failing.
    """

    def __init__(self, limits: Mapping[str, tuple[int, float]], rates: Mapping[str, int] | None = None,
                 *, queues: Mapping[str, float] | None = None, clock: Callable[[], float] = time.monotonic,
                 poll_s: float = 1.0) -> None:
        self._limits = {source: (max(0, cap), max(0.0, seconds)) for source, (cap, seconds) in limits.items()}
        self._rates = {source: max(0, per_minute) for source, per_minute in (rates or {}).items()}
        self._queues = {source: max(0.0, seconds) for source, seconds in (queues or {}).items()}
        self._admitted: dict[str, deque[float]] = {}
        self._clock = clock
        self._poll_s = max(0.001, poll_s)
        self._inflight: dict[str, int] = {}
        self._waiters: set[asyncio.Future[None]] = set()
        self._waiting: dict[str, int] = {}
        self.total_acquired: dict[str, int] = {}
        self.total_rejected_busy: dict[str, int] = {}
        self.total_rejected_rate: dict[str, int] = {}
        self.total_queue_timeouts: dict[str, int] = {}
        self.total_queue_waits: dict[str, int] = {}
        self.total_queue_expired: dict[str, int] = {}

    def _window(self, source: str) -> deque[float]:
        """Admissions of ``source`` within the last rolling minute (older ones are dropped)."""
        window = self._admitted.setdefault(source, deque())
        horizon = self._clock() - _RATE_WINDOW_S
        while window and window[0] <= horizon:
            window.popleft()
        return window

    def draining(self, source: str) -> bool:
        """Whether ``source`` reached its per-minute cap and admits nothing new until the window frees."""
        cap = self._rates.get(source, 0)
        return cap > 0 and len(self._window(source)) >= cap

    def _blocked(self, source: str) -> str | None:
        """The capacity refusal code for ``source`` right now, without counting it."""
        limit, _ = self._limits.get(source, (0, 0.0))
        if limit > 0 and self._inflight.get(source, 0) >= limit:
            return f"{source}_busy"
        if self.draining(source):
            return f"{source}_rate_draining"
        return None

    def _refusal(self, source: str) -> str | None:
        refusal = self._blocked(source)
        if refusal is not None:
            counters = self.total_rejected_busy if refusal.endswith("_busy") else self.total_rejected_rate
            counters[source] = counters.get(source, 0) + 1
        return refusal

    def queue_seconds(self, source: str) -> float:
        """How long a request may wait for this source's capacity when nothing else can serve it (0 = never)."""
        return self._queues.get(source, 0.0)

    def _rate_free_in(self, source: str) -> float | None:
        """Seconds until the per-minute window admits again, or None when the window is not what blocks."""
        if not self.draining(source):
            return None
        window = self._window(source)
        return max(0.0, window[0] + _RATE_WINDOW_S - self._clock())

    def _wake(self) -> None:
        waiters, self._waiters = self._waiters, set()
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def wait_for_capacity(self, sources: Sequence[str], deadline: float) -> str | None:
        """Wait until one of ``sources`` could admit a request; return it, or None once ``deadline`` passes.

        ``deadline`` is on the ``time.monotonic`` clock. A released slot wakes waiters at once; a draining
        window is re-checked when its oldest admission ages out (and at least every poll interval).
        Nothing is admitted here: the caller still goes through ``admit``, which may lose the race.
        """
        unique = tuple(dict.fromkeys(sources))
        if not unique:
            return None
        loop = asyncio.get_running_loop()
        for source in unique:
            self._waiting[source] = self._waiting.get(source, 0) + 1
            self.total_queue_waits[source] = self.total_queue_waits.get(source, 0) + 1
        try:
            while True:
                for source in unique:
                    if self._blocked(source) is None:
                        return source
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    for source in unique:
                        self.total_queue_expired[source] = self.total_queue_expired.get(source, 0) + 1
                    return None
                hints = [hint for source in unique if (hint := self._rate_free_in(source)) is not None]
                waiter: asyncio.Future[None] = loop.create_future()
                self._waiters.add(waiter)
                try:
                    await asyncio.wait({waiter}, timeout=min(remaining, self._poll_s, *hints) if hints
                                       else min(remaining, self._poll_s))
                finally:
                    self._waiters.discard(waiter)
                    if not waiter.done():
                        waiter.cancel()
        finally:
            for source in unique:
                left = self._waiting.get(source, 0) - 1
                if left > 0:
                    self._waiting[source] = left
                else:
                    self._waiting.pop(source, None)

    def content_deadline(self, source: str) -> float | None:
        """Absolute event-loop deadline for headers and first content, or None if disabled."""
        _, seconds = self._limits.get(source, (0, 0.0))
        return asyncio.get_running_loop().time() + seconds if seconds > 0 else None

    def busy(self, source: str) -> str | None:
        """``<source>_busy`` at the in-flight limit, ``<source>_rate_draining`` at the per-minute cap."""
        return self._refusal(source)

    def admit(self, source: str) -> str | None:
        """Take a slot and record the admission; return the refusal reason instead when it cannot."""
        limit, _ = self._limits.get(source, (0, 0.0))
        if limit <= 0 and self._rates.get(source, 0) <= 0:
            return None
        refusal = self._refusal(source)
        if refusal is not None:
            return refusal
        if self._rates.get(source, 0) > 0:
            self._window(source).append(self._clock())
        if limit > 0:
            self._inflight[source] = self._inflight.get(source, 0) + 1
        self.total_acquired[source] = self.total_acquired.get(source, 0) + 1
        return None

    def acquire(self, source: str) -> bool:
        """Take a slot and record the admission (always succeeds for unlimited sources)."""
        return self.admit(source) is None

    def release(self, source: str) -> None:
        """Return a slot taken by ``acquire`` and wake requests waiting for capacity."""
        if self._limits.get(source, (0, 0.0))[0] <= 0:
            return
        current = self._inflight.get(source, 0)
        if current <= 1:
            self._inflight.pop(source, None)
        else:
            self._inflight[source] = current - 1
        self._wake()

    def note_queue_timeout(self, source: str) -> None:
        """Count a pre-content queue timeout."""
        self.total_queue_timeouts[source] = self.total_queue_timeouts.get(source, 0) + 1

    def status(self, first_content_seconds: float | None = None) -> dict[str, Any]:
        """Per-channel limits and counters, retaining the legacy AI Studio view."""
        counters = {"inflight": dict(self._inflight), "total_acquired": dict(self.total_acquired),
                    "total_rejected_busy": dict(self.total_rejected_busy),
                    "total_rejected_rate": dict(self.total_rejected_rate),
                    "total_queue_timeouts": dict(self.total_queue_timeouts),
                    "waiting": dict(self._waiting), "total_queue_waits": dict(self.total_queue_waits),
                    "total_queue_expired": dict(self.total_queue_expired)}
        aistudio_cap, aistudio_seconds = self._limits.get("aistudio", (0, 0.0))
        legacy_seconds = aistudio_seconds if first_content_seconds is None else max(0.0, first_content_seconds)
        return {"aistudio_max_inflight": aistudio_cap, "aistudio_first_content_seconds": legacy_seconds,
                **counters, "channels": {
                    source: {"max_inflight": cap, "first_content_seconds": seconds,
                             "max_per_minute": self._rates.get(source, 0),
                             "queue_seconds": self._queues.get(source, 0.0),
                             "admitted_last_minute": len(self._window(source)), "draining": self.draining(source),
                             **{key: counts.get(source, 0) for key, counts in counters.items()}}
                    for source, (cap, seconds) in self._limits.items()
                }}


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
