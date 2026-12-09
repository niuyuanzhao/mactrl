"""Exclusive code-server ownership and graceful socket handoff."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from math import isfinite
import os
from pathlib import Path
import stat
from time import monotonic

from mpcore.fs import _lock_path_for, file_lock, write_file_locked
from mpcore.lease import ExclusiveLease, LeaseGrant, LeaseRejectedError

_Identity = tuple[str, int]
_CloseSocket = Callable[[int, str], None]
_EVICTED = 4409
_MAX_GENERATION = (1 << 53) - 1  # Exact on browser clients.


@dataclass
class _Handoff:
    grant: LeaseGrant
    previous: _Identity
    completion: asyncio.Task[None]
    claimants: int = 0


def _reserve_generation(path: Path, minimum: int) -> int:
    with file_lock(_lock_path_for(path)):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            stored = 0
        else:
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ValueError("Code-server generation state must be a regular file.")
                digits = len(str(_MAX_GENERATION))
                raw = handle.read(digits + 2).removesuffix(b"\n")
                if len(raw) > digits or not raw.isdigit():
                    raise ValueError("Malformed code-server generation state.")
                stored = int(raw)
        generation = max(stored, minimum) + 1
        if generation > _MAX_GENERATION:
            raise ValueError("Code-server generation exceeds the supported range.")
        write_file_locked(path, f"{generation}\n".encode("ascii"), mode="atomic", file_mode=0o600, already_locked=True)
        return generation


class CodeServerOwner:
    """Adapt the core lease on one event loop with one active owner per code-server.

    A state path in the caller's private local state directory preserves only the generation
    high-water mark across owner restarts, not the current holder or its sockets.
    """

    def __init__(
        self, lease: ExclusiveLease | None = None, *, clock: Callable[[], float] = monotonic,
        release_wait: float = 2.5, settle: float = 0.5, recent_release: float = 30.0,
        state_path: Path | None = None,
    ) -> None:
        if any(not isfinite(value) or value < 0 for value in (release_wait, settle, recent_release)):
            raise ValueError("Handoff intervals must be nonnegative and finite.")
        self._lease = ExclusiveLease(clock=clock) if lease is None else lease
        if state_path is not None and self._lease.snapshot().holder is not None:
            raise ValueError("Persistent code-server ownership requires a vacant lease.")
        self._state_path = state_path
        self._generation_offset = 0
        self._claims = asyncio.Lock()
        self._handoff: _Handoff | None = None
        self._clock = clock
        self._release_wait = release_wait
        self._settle = settle
        self._recent_release = recent_release
        self._last_release: tuple[_Identity, float] | None = None
        self._waiters: dict[_Identity, asyncio.Event] = {}
        self._sockets: dict[object, tuple[_Identity, _CloseSocket]] = {}

    async def claim(self, holder_id: str) -> LeaseGrant:
        """Fence reconnects before waiting for release; join an in-flight claim by the same holder."""
        if not isinstance(holder_id, str) or not holder_id:
            raise ValueError("holder_id must be a nonempty string.")
        async with self._claims:
            handoff = self._handoff
            if handoff is None or handoff.grant.holder_id != holder_id:
                generation = None
                offset = self._generation_offset
                if self._state_path is not None:
                    minimum = self._lease.snapshot().generation + offset
                    generation = await asyncio.to_thread(_reserve_generation, self._state_path, minimum)
                grant, previous = self._lease.acquire(holder_id)
                if generation is not None:
                    # The core lease stays process-local; the wire generation includes the durable offset.
                    self._generation_offset = generation - grant.generation
                    grant = grant.model_copy(update={"generation": generation})
                current = (grant.holder_id, grant.generation)
                if previous is None or previous.holder_id == holder_id:
                    self._drop_sockets(current)
                    return grant
                prior = (previous.holder_id, previous.generation + offset)
                event = self._waiters[prior] = asyncio.Event()
                recent = self._last_release
                self._last_release = None
                if recent is not None and recent[0] == prior and self._clock() - recent[1] < self._recent_release:
                    event.set()
                handoff = self._handoff = _Handoff(
                    grant, prior, asyncio.create_task(self._wait_for_release(prior, event)),
                )
            handoff.claimants += 1

        grant = handoff.grant
        try:
            await asyncio.shield(handoff.completion)
        finally:
            handoff.claimants -= 1
            if handoff.completion.done() or not handoff.claimants:
                self._waiters.pop(handoff.previous, None)
                if self._handoff is handoff:
                    self._handoff = None
                    self._drop_sockets((grant.holder_id, grant.generation))
                if not handoff.completion.done():
                    handoff.completion.cancel()
                    await asyncio.gather(handoff.completion, return_exceptions=True)
        self.verify_reconnect(grant.holder_id, grant.generation)
        return grant

    def _is_current(self, holder_id: str, generation: int) -> bool:
        return type(generation) is int and self._lease.verify(holder_id, generation - self._generation_offset)

    def verify_reconnect(self, holder_id: str, generation: int) -> None:
        """Reject a stale or unnumbered reconnect with WebSocket close code 4409."""
        if not self._is_current(holder_id, generation):
            raise LeaseRejectedError(_EVICTED, "Code-server lease is no longer current.")

    def register_socket(self, holder_id: str, generation: int, close: _CloseSocket) -> Callable[[], None]:
        """Register a current socket and return its idempotent removal callback."""
        self.verify_reconnect(holder_id, generation)
        token = object()
        self._sockets[token] = ((holder_id, generation), close)

        def unregister() -> None:
            self._sockets.pop(token, None)

        return unregister

    def released(self, holder_id: str, generation: int) -> bool:
        """Record a graceful-release acknowledgement for the current or awaited grant."""
        if type(generation) is not int:
            return False
        key = (holder_id, generation)
        if self._is_current(*key):
            self._last_release = (key, self._clock())
            return True
        event = self._waiters.get(key)
        if event is None:
            return False
        event.set()
        return True

    async def _wait_for_release(self, previous: _Identity, event: asyncio.Event) -> None:
        try:
            async with asyncio.timeout(self._release_wait):
                await event.wait()
        except TimeoutError:
            return
        finally:
            self._waiters.pop(previous, None)
        await asyncio.sleep(self._settle)

    def _drop_sockets(self, current: _Identity) -> None:
        loop = asyncio.get_running_loop()
        for token, (owner, close) in tuple(self._sockets.items()):
            if not self._is_current(*current):
                return
            if owner != current and self._sockets.pop(token, None) is not None:
                try:
                    close(_EVICTED, "Code-server ownership transferred.")
                except Exception as exc:
                    loop.call_exception_handler({"message": "Code-server socket eviction failed.", "exception": exc})
