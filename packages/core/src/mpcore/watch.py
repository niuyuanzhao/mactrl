"""Incremental SSE framing and loop-local replay subscriptions."""

from __future__ import annotations

import asyncio
import copy
import re
from collections import deque
from collections.abc import Callable, Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class WatchEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    seq: int
    event: str
    data: Any


class SseEvent(BaseModel):
    id: str | None = None
    event: str | None = None
    data: str = ""
    retry: int | None = None


_LINE_END = re.compile(r"\r\n|[\r\n]")


class SseFramer:
    @staticmethod
    def encode(event: SseEvent) -> bytes:
        lines = []
        for field, value in (("id", event.id), ("event", event.event)):
            if value is not None:
                if _LINE_END.search(value) or (field == "id" and "\0" in value):
                    raise ValueError(f"invalid SSE {field}")
                lines.append(f"{field}: {value}")
        if event.retry is not None:
            if event.retry < 0:
                raise ValueError("SSE retry must be nonnegative")
            lines.append(f"retry: {event.retry}")
        lines.extend(f"data: {line}" for line in _LINE_END.split(event.data))
        return ("\n".join(lines) + "\n\n").encode("utf-8")

    @staticmethod
    def encode_comment(text: str = "ping") -> bytes:
        return ("\n".join(f": {line}" for line in _LINE_END.split(text)) + "\n\n").encode("utf-8")


_RAW_LINE_END = re.compile(rb"\r\n|[\r\n]")


class SseParser:
    def __init__(self, *, max_frame_bytes: int = 1_048_576) -> None:
        if max_frame_bytes <= 0:
            raise ValueError("max_frame_bytes must be positive")
        self._max_frame_bytes = max_frame_bytes
        self._raw_frame = bytearray()
        self._raw_line = bytearray()
        self._bom_pending = True
        self._after_cr = False
        self._after_frame_cr = False
        self._data: list[str] = []
        self._id: str | None = None
        self._event: str | None = None
        self._retry: int | None = None

    def feed_raw(self, chunk: bytes) -> list[tuple[SseEvent | None, bytes]]:
        """Decode complete SSE frames returning `(event_or_None, exact_wire_bytes)` pairs."""
        if not chunk:
            return []
        out: list[tuple[SseEvent | None, bytes]] = []
        pos = 0
        if self._after_cr and chunk.startswith(b"\n"):
            self._after_cr = False
            pos = 1
            if self._after_frame_cr:
                self._after_frame_cr = False
                out.append((None, b"\n"))
            else:
                self._append_raw(self._raw_frame, b"\n")
        else:
            self._after_cr = False
            self._after_frame_cr = False

        for match in _RAW_LINE_END.finditer(chunk, pos):
            seg = chunk[pos : match.start()]
            sep = match.group(0)
            self._append_raw(self._raw_line, seg)
            raw_line = bytes(self._raw_line)
            self._raw_line.clear()
            self._append_raw(self._raw_frame, raw_line + sep)
            line_text = self._decode_line(raw_line)
            if not line_text:
                event = self._finish_frame()
                frame_bytes = bytes(self._raw_frame)
                self._raw_frame.clear()
                out.append((event, frame_bytes))
                if sep == b"\r" and match.end() == len(chunk):
                    self._after_frame_cr = True
            else:
                self._parse_field(line_text)
            pos = match.end()

        if pos < len(chunk):
            self._append_raw(self._raw_line, chunk[pos:])
        self._after_cr = chunk.endswith(b"\r")
        return out

    def feed(self, chunk: bytes) -> list[SseEvent]:
        return [event for event, _ in self.feed_raw(chunk) if event is not None]

    def _append_raw(self, target: bytearray, data: bytes) -> None:
        if not data:
            return
        if len(self._raw_frame) + len(self._raw_line) + len(data) > self._max_frame_bytes:
            self._reset_partial()
            raise ValueError(f"SSE frame exceeds max_frame_bytes ({self._max_frame_bytes})")
        target.extend(data)

    def _decode_line(self, raw_line: bytes) -> str:
        if self._bom_pending:
            self._bom_pending = False
            if raw_line.startswith(b"\xef\xbb\xbf"):
                raw_line = raw_line[3:]
        return raw_line.decode("utf-8", errors="replace")

    def _reset_partial(self) -> None:
        self._raw_frame.clear()
        self._raw_line.clear()
        self._after_cr = False
        self._after_frame_cr = False
        self._data.clear()
        self._event = None
        self._retry = None

    def _finish_frame(self) -> SseEvent | None:
        event = None
        if self._data:
            event = SseEvent(id=self._id, event=self._event, data="\n".join(self._data), retry=self._retry)
            self._data.clear()
            self._retry = None
        self._event = None
        return event

    def _parse_field(self, line: str) -> None:
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "data":
            self._data.append(value)
        elif field == "id" and "\0" not in value:
            self._id = value
        elif field == "event":
            self._event = value
        elif field == "retry" and value.isascii() and value.isdecimal():
            try:
                self._retry = int(value)
            except ValueError:
                return
        return None


class WatchSubscription:
    def __init__(self, hub: WatchHub, initial: Iterable[WatchEvent]) -> None:
        self._hub = hub
        self._replay = deque(initial)
        self._live: deque[WatchEvent] = deque(maxlen=hub._queue_capacity)
        self._ready = asyncio.Event()
        self._closed = False

    def __enter__(self) -> WatchSubscription:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    async def __aenter__(self) -> WatchSubscription:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __aiter__(self) -> WatchSubscription:
        return self

    async def __anext__(self) -> WatchEvent:
        return await self.get()

    async def get(self, timeout: float | None = None) -> WatchEvent:
        async with asyncio.timeout(timeout):
            while not self._closed:
                if self._replay:
                    event = self._replay.popleft()
                    return event.model_copy(update={"data": copy.deepcopy(event.data)})
                if self._live:
                    event = self._live.popleft()
                    return event.model_copy(update={"data": copy.deepcopy(event.data)})
                self._ready.clear()
                await self._ready.wait()
        raise StopAsyncIteration

    def close(self) -> None:
        self._hub._subscribers.discard(self)
        self._closed = True
        self._replay.clear()
        self._live.clear()
        self._ready.set()

    def _offer(self, event: WatchEvent, *, replace: bool = False) -> None:
        if replace:
            self._replay.clear()
            self._live.clear()
        self._live.append(event)
        self._ready.set()


class WatchHub:
    """Use on one event loop. Snapshot callbacks must be synchronous and non-reentrant."""

    def __init__(
        self,
        replay_capacity: int = 256,
        queue_capacity: int = 128,
        on_overflow: Literal["resync", "drop_oldest"] = "resync",
        snapshot_fn: Callable[[], Any] | None = None,
        max_subscribers: int = 256,
    ) -> None:
        if replay_capacity < 0 or queue_capacity <= 0 or max_subscribers <= 0:
            raise ValueError("replay capacity must be nonnegative and queue/subscriber capacities positive")
        if on_overflow not in ("resync", "drop_oldest"):
            raise ValueError("invalid watch overflow policy")
        self._history: deque[WatchEvent] = deque(maxlen=replay_capacity)
        self._queue_capacity = queue_capacity
        self._on_overflow = on_overflow
        self._snapshot_fn = snapshot_fn
        self._max_subscribers = max_subscribers
        self._seq = 0
        self._subscribers: set[WatchSubscription] = set()

    @property
    def subscriber_count(self) -> int:
        """Open subscriptions, including clients that went away without closing theirs yet."""
        return len(self._subscribers)

    def publish(self, event: str, data: Any) -> WatchEvent:
        frame = WatchEvent(seq=self._seq + 1, event=event, data=copy.deepcopy(data))
        overflowing = {
            sub for sub in self._subscribers if len(sub._live) == self._queue_capacity
        } if self._on_overflow == "resync" else set()
        self._seq = frame.seq
        self._history.append(frame)
        for sub in list(self._subscribers):
            if sub in overflowing:
                resync = self._snapshot_isolated("resync", frame.seq)
                sub._offer(resync, replace=True)
            else:
                sub._offer(frame)
        return frame

    def subscribe(self, *, after_seq: int | None = None) -> WatchSubscription:
        if len(self._subscribers) >= self._max_subscribers:
            raise RuntimeError(f"watch hub subscriber limit reached ({self._max_subscribers})")
        initial: Iterable[WatchEvent] = ()
        if after_seq is not None:
            oldest = self._history[0].seq if self._history else self._seq + 1
            if after_seq < oldest - 1 or after_seq > self._seq:
                initial = (self._snapshot_isolated("resync", self._seq),)
            else:
                initial = tuple(frame for frame in self._history if frame.seq > after_seq)
        elif self._snapshot_fn is not None:
            initial = (self._snapshot_isolated("watch_sync", self._seq),)
        sub = WatchSubscription(self, initial)
        self._subscribers.add(sub)
        return sub

    def _snapshot(self, event: str, seq: int) -> WatchEvent:
        data = copy.deepcopy(self._snapshot_fn()) if self._snapshot_fn is not None else None
        return WatchEvent(seq=seq, event=event, data=data)

    def _snapshot_isolated(self, event: str, seq: int) -> WatchEvent:
        try:
            return self._snapshot(event, seq)
        except Exception:
            return WatchEvent(seq=seq, event=event, data={"snapshot_error": True})
