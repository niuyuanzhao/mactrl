"""Stream admission helpers: per-source concurrency, pre-commit peeking, and local token estimates."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from mpcore.watch import SseParser

from .executor import AnthropicEvent, CandidateFailure, CandidateStream, is_preamble
from .failures import UpstreamFailure, classify_transport_error, from_event, local
from .shaping import REASONING_REFUSAL_CODE, is_reasoning_refusal_delta
from .thought_signatures import ChatSSECapture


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

    def release(self, source: str) -> None:
        """Return a slot taken by ``admit`` and wake requests waiting for capacity."""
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


_T = TypeVar("_T")


class _Peek(Generic[_T]):
    def __init__(self, source: AsyncIterator[_T], *, prefix: list[_T] | None = None,
                 pending: asyncio.Future[_T] | None = None, complete: bool = False,
                 failure: UpstreamFailure | None = None) -> None:
        self.source = source
        self.prefix: list[_T] = list(prefix) if prefix is not None else []
        self.pending = pending
        self.complete = complete
        self.closed = False
        self.failure = failure

    async def _items(self) -> AsyncIterator[_T]:
        for item in self.prefix:
            yield item
        if self.pending is not None:
            try:
                yield await self.pending
            except StopAsyncIteration:
                return
        if not self.complete:
            while True:
                try:
                    yield await anext(self.source)
                except StopAsyncIteration:
                    return

    async def _close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if self.pending is not None:
                if not self.pending.done():
                    self.pending.cancel()
                await asyncio.gather(self.pending, return_exceptions=True)
        finally:
            close = getattr(self.source, "aclose", None)
            if close is not None:
                await close()

    async def _read(self, observe: Callable[[_T], bool], *, size: Callable[[_T], int], peek_seconds: float,
                    peek_bytes: int, content_deadline: float | None, eof_ok: bool = True,
                    require_text: bool = False) -> None:
        loop = asyncio.get_running_loop()
        deadline = content_deadline if content_deadline is not None else loop.time() + peek_seconds
        held = 0
        try:
            while held < peek_bytes:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    if content_deadline is not None:
                        raise _content_timeout("queue_timeout before first content event")
                    return
                pending = self.pending = asyncio.ensure_future(anext(self.source))
                done, _ = await asyncio.wait({pending}, timeout=remaining)
                if not done:
                    if content_deadline is not None:
                        raise _content_timeout("queue_timeout waiting for first content event")
                    return
                self.pending = None
                try:
                    item = pending.result()
                except StopAsyncIteration:
                    self.complete = True
                    if eof_ok and not require_text:
                        return
                    break
                self.prefix.append(item)
                held += size(item)
                if observe(item):
                    return
            if require_text:
                raise CandidateFailure(local("empty_text_response", status=200, phase="pre_stream"))
            if content_deadline is not None:
                raise _content_timeout("preamble_bytes_exceeded_without_content")
        except CandidateFailure as exc:
            self.failure = exc.failure.at("pre_stream")
            await self._close()
        except BaseException:
            await self._close()
            raise


def _content_timeout(message: str) -> CandidateFailure:
    return CandidateFailure(local("queue_timeout", phase="pre_stream", message=message))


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


async def peek_until_commit(stream: CandidateStream, *, peek_seconds: float, peek_bytes: int,
                            content_deadline: float | None = None, detect_refusal: bool = False,
                            require_text: bool = False) -> _Peek[AnthropicEvent]:
    """Hold the typed preamble until commitment or hand off a soft-timed-out read."""
    peek = _Peek(stream)
    saw_block = False

    def observe(event: AnthropicEvent) -> bool:
        nonlocal saw_block
        kind = event.data.get("type") or event.name
        if detect_refusal:
            if kind in ("content_block_start", "content_block_delta"):
                saw_block = True
            elif not saw_block and is_reasoning_refusal_delta(event.data):
                raise CandidateFailure(local(REASONING_REFUSAL_CODE, status=200, phase="pre_stream"))
        if require_text:
            if is_preamble(event) or kind == "content_block_stop":
                return False
            if kind in ("content_block_start", "content_block_delta"):
                block = event.data.get("content_block" if kind == "content_block_start" else "delta") or {}
                block_type = block.get("type")
                if block_type in ("thinking", "redacted_thinking", "thinking_delta", "signature_delta"):
                    return False
                if block_type in ("text", "text_delta"):
                    return bool(str(block.get("text") or "").strip())
            if kind in ("message_delta", "message_stop"):
                raise CandidateFailure(local("empty_text_response", status=200, phase="pre_stream"))
            return True
        return _content_event(event) if content_deadline is not None else not is_preamble(event)

    await peek._read(observe, size=lambda event: len(event.frame), peek_seconds=peek_seconds,
                     peek_bytes=peek_bytes, content_deadline=content_deadline, require_text=require_text)
    return peek


@dataclass
class _RawDelta:
    content: bool = False
    text: bool = False
    terminal: bool = False
    captures: list[dict[str, Any]] = field(default_factory=list)


class _RawFold:
    """Fold raw SSE into accounting facts without retaining an event history."""

    def __init__(self, dialect: str, status: int, capture: ChatSSECapture | None) -> None:
        self.chat = dialect == "openai"
        self.status = status
        self.capture = capture
        self.parser = SseParser(max_frame_bytes=16 * 1024 * 1024)
        self.prefix: deque[_RawDelta] = deque()
        self.terminal = self.capture_done = False
        self.failure: UpstreamFailure | None = None
        self.response: dict[str, Any] = {}
        self.role = "assistant"
        self.parts: list[str] = []
        self.finish_reason = self.base_id = self.model = None
        self.created: int | None = None
        self.usage: dict[str, Any] = {}

    def _feed(self, chunk: bytes, *, peeking: bool = False) -> tuple[bool, _RawDelta]:
        commit = False
        delta = _RawDelta()
        try:
            frames = self.parser.feed_raw(chunk)
        except ValueError:
            self.failure = local("invalid_response_envelope", phase="stream")
            if peeking:
                raise CandidateFailure(self.failure) from None
            return False, delta
        for event, _ in frames:
            if event is None or not (raw := event.data.strip()):
                continue
            if raw == "[DONE]":
                self.capture_done = True
                if self.failure is None:
                    self.terminal = delta.terminal = True
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                # Malformed but nonempty data historically ends a raw peek.
                commit = True
                continue
            except RecursionError:
                self.failure = local("invalid_response_envelope", phase="stream")
                if peeking:
                    raise CandidateFailure(self.failure) from None
                break
            kind = event.event or (str(obj.get("type") or "") if isinstance(obj, dict) else "")
            if not isinstance(obj, dict):
                if kind not in ("response.created", "response.in_progress"):
                    commit = True
                continue
            choices = obj.get("choices")
            if self.capture is not None and not self.capture_done and isinstance(choices, list) and any(
                isinstance(c, dict) and isinstance(c.get("delta"), dict) and c["delta"].get("tool_calls") for c in choices
            ):
                cap_event: dict[str, Any] = {"choices": choices}
                if isinstance(obj.get("model"), str):
                    cap_event["model"] = obj["model"]
                delta.captures.append(cap_event)
            if self.failure is not None:
                continue
            if kind == "error" or obj.get("type") == "error" or obj.get("error") is not None:
                self.failure = from_event(obj, status=self.status, force=True) or local("invalid_response_envelope")
            elif kind == "response.failed" or (peeking and obj.get("type") == "response.failed"):
                body = obj if peeking else obj.get("response")
                self.failure = from_event(body if isinstance(body, dict) else obj, status=self.status, force=True)
                self.failure = self.failure or local("response_failed")
            if self.failure is not None:
                if peeking:
                    raise CandidateFailure(self.failure)
                break
            if kind not in ("response.created", "response.in_progress") and choices != []:
                commit = True
            if self.chat:
                self._chat_chunk(obj, choices, delta)
            else:
                if not self.terminal and isinstance(obj.get("response"), dict):
                    self.response = obj["response"]
                if kind in ("response.completed", "response.incomplete"):
                    self.terminal = delta.terminal = True
                delta.text |= kind == "response.output_text.delta"
                delta.content |= kind in ("response.output_text.delta", "response.reasoning_summary_text.delta",
                                          "response.reasoning_text.delta", "response.function_call_arguments.delta",
                                          "response.output_item.added")
        return commit, delta

    def _chat_chunk(self, obj: dict[str, Any], choices: Any, delta: _RawDelta) -> None:
        self.base_id = self.base_id or (obj.get("id") if isinstance(obj.get("id"), str) else None)
        self.model = self.model or (obj.get("model") if isinstance(obj.get("model"), str) else None)
        self.created = self.created or (obj.get("created") if isinstance(obj.get("created"), int) else None)
        if isinstance(obj.get("usage"), Mapping):
            self.usage.update(obj["usage"])
        if not isinstance(choices, list) or not choices or not isinstance(ch0 := choices[0], Mapping):
            return
        if isinstance(chunk := ch0.get("delta"), Mapping):
            if isinstance(chunk.get("role"), str):
                self.role = chunk["role"]
            if isinstance(chunk.get("content"), str):
                self.parts.append(chunk["content"])
            delta.text |= bool(chunk.get("content"))
            delta.content |= any(chunk.get(k) for k in ("content", "reasoning_content", "tool_calls"))
        if isinstance(ch0.get("finish_reason"), str) and ch0["finish_reason"]:
            self.finish_reason = ch0["finish_reason"]

    def _peek(self, chunk: bytes) -> bool:
        commit, delta = self._feed(chunk, peeking=True)
        self.prefix.append(delta)
        return commit

    def _project(self, delta: _RawDelta, timings: dict[str, Any]) -> None:
        now = time.monotonic()
        if delta.content:
            timings["first_content_at"] = timings["first_content_at"] or now
            timings["last_content_at"] = now
        if delta.text:
            timings["first_text_at"] = timings["first_text_at"] or now
        if delta.terminal:
            timings["terminal_at"] = now

    def _finish_capture(self) -> None:
        # The signature observer has always accepted an unterminated final frame.
        if self.capture is None or self.capture_done:
            return
        for event in self.parser.feed(b"\n\n"):
            if event.data.strip() == "[DONE]":
                return
            try:
                self.capture.feed_event(json.loads(event.data))
            except (ValueError, RecursionError):
                continue

    def _result(self) -> dict[str, Any]:
        if not self.chat:
            return self.response
        return {
            "id": self.base_id or f"chatcmpl_{uuid.uuid4().hex}", "object": "chat.completion",
            "created": self.created or int(time.time()), "model": self.model or "",
            "choices": [{"index": 0, "message": {"role": self.role, "content": "".join(self.parts)},
                         "finish_reason": self.finish_reason or "stop"}], "usage": self.usage,
        }


class _RawSource:
    def __init__(self, source: AsyncIterator[bytes]) -> None:
        self.source = source
        self.iterator: AsyncIterator[bytes] | None = None

    async def __anext__(self) -> bytes:
        """Read a raw chunk, classifying transport errors without touching its bytes."""
        try:
            if self.iterator is None:
                self.iterator = aiter(self.source)
            return await anext(self.iterator)
        except StopAsyncIteration:
            raise
        except Exception as exc:
            raise CandidateFailure(classify_transport_error(exc, phase="stream")) from None

    async def aclose(self) -> None:
        """Close the byte stream or its iterator, but not both."""
        close = getattr(self.source, "aclose", None) or getattr(self.iterator, "aclose", None)
        if close is not None:
            await close()
