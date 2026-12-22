"""Persisted exclusive owner and bounded-handover coordinator for the code-server layer (SM06)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any

from tornado import websocket

from mpcore.fs import write_file_locked
from mpcore.lease import ExclusiveLease, LeaseGrant

_INST_RE = re.compile(r"^[a-z0-9]{6,64}$")
STATE_FILE_NAME = "code-owner.json"
MAX_STATE_BYTES = 2 * 1024 * 1024
OWNER_POLL_SECONDS = 25.0
_MAX_SOCKET_TAG = 128
_MAX_STATE_FILE_BYTES = MAX_STATE_BYTES + 64 * 1024
_HANDOVER_WAIT_SECONDS = 2.5
_HANDOVER_SETTLE_SECONDS = 0.5
_RECENT_RELEASE_FAST_SECONDS = 30.0


def _validate_inst(inst: str) -> str:
    if not isinstance(inst, str) or not _INST_RE.fullmatch(inst):
        raise ValueError("code-server instance id must match ^[a-z0-9]{6,64}$.")
    return inst


def _read_regular_bounded(path: Path) -> bytes | None:
    """Read a small regular file; refuse symlinks, FIFOs, and oversize files (None)."""
    # O_NOFOLLOW + O_NONBLOCK: refuse symlinked leases and never block on a planted FIFO.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_STATE_FILE_BYTES:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_STATE_FILE_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def migrate_legacy_owner_file(legacy_path: Path | str, state_path: Path | str) -> bool:
    """Import a legacy ``{"owner", "snapshot"}`` code-owner file once; True when a new file was created.

    Runs only while ``state_path`` does not exist; the legacy file is never modified. An invalid
    owner id or snapshot is dropped rather than imported.
    """
    target = Path(state_path)
    if os.path.lexists(target):
        return False
    raw = _read_regular_bounded(Path(legacy_path).expanduser())
    if raw is None:
        return False
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    owner = parsed.get("owner")
    snapshot = parsed.get("snapshot")
    doc: dict[str, Any] = {
        "owner": owner if isinstance(owner, str) and _INST_RE.fullmatch(owner) else None,
        "generation": 0,
        "state": None,
    }
    if isinstance(snapshot, dict):
        try:
            _validate_state_payload(snapshot)
        except ValueError:
            pass
        else:
            doc["state"] = snapshot
    data = (json.dumps(doc, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    try:
        write_file_locked(target, data, mode="create_exclusive", file_mode=0o600)
    except FileExistsError:
        return False
    return True


def _validate_state_payload(payload: Mapping[str, Any]) -> bytes:
    if not isinstance(payload, Mapping):
        raise ValueError("State payload must be a JSON object.")
    db_name = payload.get("db")
    if not isinstance(db_name, str) or not db_name.startswith("vscode-web-state-db-"):
        raise ValueError("State payload 'db' must start with 'vscode-web-state-db-'.")
    encoded = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_STATE_BYTES:
        raise ValueError("State payload exceeds 2 MiB limit.")
    return encoded


@dataclass
class _OwnerWaiter:
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event
    inst: str


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _close_socket(sock: Any, reason: str) -> None:
    try:
        sock.close(code=4409, reason=reason)
    except Exception:
        pass


def _wake(waiters: list[_OwnerWaiter]) -> None:
    for waiter in waiters:
        if not waiter.loop.is_closed():
            try:
                waiter.loop.call_soon_threadsafe(waiter.event.set)
            except RuntimeError:
                pass


class CodeOwnerService:
    """Persisted exclusive owner and bounded-handover coordinator for code-server (SM06).

    A claim displaces the previous owner. The predecessor may hand over one final state
    snapshot inside a bounded window; the claimer's reply waits for that handover (or the
    window) so the new page starts with the inherited state. Once the handover settles every
    proxied WebSocket not tagged with the claimer's id (untagged ones included) is closed with
    4409. A ``released`` notice only shortens a successor's wait; it never gives up ownership,
    so the releasing page's reconnects stay admitted.
    """

    def __init__(
        self,
        state_path: Path | str,
        *,
        clock: Callable[[], float] = time.monotonic,
        handover_wait_s: float = _HANDOVER_WAIT_SECONDS,
        handover_settle_s: float = _HANDOVER_SETTLE_SECONDS,
        recent_release_s: float = _RECENT_RELEASE_FAST_SECONDS,
        legacy_path: Path | str | None = None,
    ) -> None:
        self._state_path = Path(state_path)
        self._clock = clock
        self._handover_wait_s = float(handover_wait_s)
        self._handover_settle_s = float(handover_settle_s)
        self._recent_release_s = float(recent_release_s)
        self._lease = ExclusiveLease(clock=clock)
        self._lock = threading.Lock()
        self._waiters: list[_OwnerWaiter] = []
        self._handover_waiters: list[_OwnerWaiter] = []
        self._sockets: dict[str, dict[websocket.WebSocketHandler, asyncio.AbstractEventLoop | None]] = {}
        self._handover_from: str | None = None
        self._handover_until: float = 0.0
        self._handover_gen: int = 0
        self._handover_completed_gen: int = 0
        self._released_at: dict[str, float] = {}
        self._state_payload: dict[str, Any] | None = None
        if legacy_path is not None:
            migrate_legacy_owner_file(legacy_path, self._state_path)
        self._load_persisted_state()

    @classmethod
    def for_config(cls, config: Any) -> CodeOwnerService:
        """Build the service at ``<state_dir>/code-owner.json``, importing ``proxies.legacy_code_owner_file`` once."""
        from mpworkspace.proxy.settings import load_subport_settings

        legacy = load_subport_settings(config).legacy_code_owner_file
        return cls(Path(config.state_dir) / STATE_FILE_NAME, legacy_path=legacy)

    def _load_persisted_state(self) -> None:
        raw = _read_regular_bounded(self._state_path)
        if raw is None:
            return
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        owner = parsed.get("owner")
        if isinstance(owner, str) and _INST_RE.fullmatch(owner):
            self._lease.acquire(owner)
        state = parsed.get("state")
        if isinstance(state, dict):
            try:
                _validate_state_payload(state)
            except ValueError:
                pass
            else:
                self._state_payload = dict(state)

    def _persist_locked(self) -> None:
        snap = self._lease.snapshot()
        doc = {
            "owner": snap.holder.holder_id if snap.holder is not None else None,
            "generation": snap.generation,
            "state": self._state_payload,
        }
        raw = (json.dumps(doc, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        write_file_locked(self._state_path, raw, mode="atomic", file_mode=0o600)

    def _notify_waiters_locked(self, new_owner: str | None) -> None:
        woken = [w for w in self._waiters if w.inst != new_owner]
        self._waiters = [w for w in self._waiters if w.inst == new_owner]
        _wake(woken)

    def _notify_handover_locked(self, inst: str) -> None:
        woken = [w for w in self._handover_waiters if w.inst == inst]
        self._handover_waiters = [w for w in self._handover_waiters if w.inst != inst]
        _wake(woken)

    def admits_socket(self, inst: str) -> bool:
        """Legacy WebSocket admission: untagged sockets, an unclaimed layer, or the current owner's tag."""
        if not inst:
            return True
        holder = self._lease.snapshot().holder
        return holder is None or holder.holder_id == inst

    def register_socket(self, inst: str, handler: websocket.WebSocketHandler) -> None:
        """Track an active code-server proxy WebSocket under its tag ('' when untagged) for takeover."""
        tag = inst if isinstance(inst, str) else ""
        loop = _running_loop()
        with self._lock:
            self._sockets.setdefault(tag[:_MAX_SOCKET_TAG], {})[handler] = loop

    def unregister_socket(self, inst: str, handler: websocket.WebSocketHandler) -> None:
        """Remove a closed code-server proxy WebSocket from displacement tracking."""
        if not isinstance(inst, str):
            return
        with self._lock:
            bucket = self._sockets.get(inst[:_MAX_SOCKET_TAG])
            if bucket is not None:
                bucket.pop(handler, None)
                if not bucket:
                    self._sockets.pop(inst[:_MAX_SOCKET_TAG], None)

    def drop_sockets(
        self, keep: str, *, reason: str = "taken over", expected_generation: int | None = None,
    ) -> int:
        """Close (4409) every tracked socket not tagged ``keep``; fenced by ``expected_generation`` when given."""
        with self._lock:
            if expected_generation is not None and self._lease.snapshot().generation != expected_generation:
                return 0
            tags = [tag for tag in self._sockets if tag != keep]
            victims = [item for tag in tags for item in self._sockets.pop(tag).items()]
        current = _running_loop()
        for sock, loop in victims:
            # Tornado sockets must be closed on their own loop; callers may run in a worker thread.
            if loop is not None and loop is not current and not loop.is_closed():
                loop.call_soon_threadsafe(_close_socket, sock, reason)
            else:
                _close_socket(sock, reason)
        return len(victims)

    def owner(self) -> str | None:
        """Return the current code-server instance owner ID, or None when unclaimed."""
        holder = self._lease.snapshot().holder
        return holder.holder_id if holder is not None else None

    def snapshot(self) -> dict[str, Any]:
        """Return a read-only summary of current code-server ownership and stored snapshot presence."""
        with self._lock:
            snap = self._lease.snapshot()
            return {
                "owner": snap.holder.holder_id if snap.holder is not None else None,
                "generation": snap.generation,
                "has_state": self._state_payload is not None,
                "db": self._state_payload.get("db") if isinstance(self._state_payload, dict) else None,
            }

    def is_owner(self, inst: str) -> bool:
        """Return True strictly when inst is a valid ID matching the active code-server owner."""
        if not isinstance(inst, str) or not _INST_RE.fullmatch(inst):
            return False
        holder = self._lease.snapshot().holder
        return holder is not None and holder.holder_id == inst

    def is_displaced(self, inst: str) -> bool:
        """Return True when another instance owns code-server; an unclaimed layer displaces nobody."""
        holder = self._lease.snapshot().holder
        return holder is not None and holder.holder_id != inst

    def owner_status(self, inst: str) -> dict[str, Any]:
        """Return the legacy ``{"owner": bool}`` verdict for one instance plus diagnostic fields.

        ``owner`` is False only when another instance holds the layer (an unclaimed layer evicts
        nobody); ``owner_id`` carries the holder's id.
        """
        clean = _validate_inst(inst)
        displaced = self.is_displaced(clean)
        snap = self.snapshot()
        return {**snap, "owner": not displaced, "owner_id": snap["owner"], "is_owner": self.is_owner(clean),
                "displaced": displaced, "changed": displaced}

    def accepts_state(self, inst: str) -> bool:
        """Return True if inst is current owner or the prior owner inside its bounded handover window."""
        if not isinstance(inst, str) or not _INST_RE.fullmatch(inst):
            return False
        with self._lock:
            holder = self._lease.snapshot().holder
            if holder is not None and holder.holder_id == inst:
                return True
            return self._handover_from == inst and self._clock() <= self._handover_until

    def claim(
        self,
        inst: str,
        *,
        on_evict: Callable[[LeaseGrant], None] | None = None,
        drop_previous: bool = True,
    ) -> dict[str, Any]:
        """Claim exclusive code-server ownership, wake displaced waiters, and optionally close other sockets."""
        clean = _validate_inst(inst)
        now = self._clock()
        evicted_id: str | None = None
        fast_release = False
        with self._lock:
            grant, previous = self._lease.acquire(clean, passive=False)
            if previous is not None and previous.holder_id != clean:
                evicted_id = previous.holder_id
                released_at = self._released_at.get(evicted_id)
                fast_release = released_at is not None and (now - released_at) <= self._recent_release_s
                if fast_release:
                    self._handover_from = None
                    self._handover_until = 0.0
                    self._handover_gen = grant.generation
                    self._handover_completed_gen = grant.generation
                else:
                    self._handover_from = evicted_id
                    self._handover_until = now + self._handover_wait_s + self._handover_settle_s
                    self._handover_gen = grant.generation
            self._released_at.pop(clean, None)
            self._persist_locked()
            self._notify_waiters_locked(clean)
            state_copy = dict(self._state_payload) if self._state_payload is not None else None
        if previous is not None and previous.holder_id != clean and on_evict is not None:
            on_evict(previous)
        if drop_previous:
            self.drop_sockets(clean)
        return {
            "ok": True,
            "owner": clean,
            "generation": grant.generation,
            "evicted": evicted_id,
            "fast_release": fast_release,
            "state": state_copy,
        }

    async def _await_waiter(
        self,
        bucket: list[_OwnerWaiter],
        inst: str,
        timeout_s: float,
        check_ready: Callable[[], bool | None],
    ) -> bool:
        loop = asyncio.get_running_loop()
        waiter = _OwnerWaiter(loop=loop, event=asyncio.Event(), inst=inst)
        with self._lock:
            immediate = check_ready()
            if immediate is not None:
                return immediate
            bucket.append(waiter)
        try:
            if timeout_s <= 0:
                return bool(check_ready())
            await asyncio.wait_for(waiter.event.wait(), timeout=timeout_s)
            return True
        except TimeoutError:
            return False
        finally:
            with self._lock:
                try:
                    bucket.remove(waiter)
                except ValueError:
                    pass

    async def _await_handover(self, inst: str, timeout_s: float, *, generation: int | None = None) -> bool:
        def ready() -> bool | None:
            if generation is not None and self._handover_completed_gen == generation:
                return True
            if self._handover_from != inst or (generation is not None and self._handover_gen != generation):
                if generation is None:
                    now = self._clock()
                    released_at = self._released_at.get(inst)
                    return released_at is not None and (now - released_at) <= self._recent_release_s
                return False
            return None

        return await self._await_waiter(self._handover_waiters, inst, timeout_s, ready)

    def claim_snapshot(self, inst: str, *, expected_generation: int | None = None) -> dict[str, Any] | None:
        """Return the stored state snapshot for a claimer unless superseded or saved by itself."""
        with self._lock:
            if expected_generation is not None and self._lease.snapshot().generation != expected_generation:
                return None
            payload = self._state_payload
            if payload is None or payload.get("inst") == inst:
                return None
            return dict(payload)

    async def claim_with_handover(self, inst: str) -> dict[str, Any]:
        """Claim, wait for the predecessor's final state or release (bounded), close other sockets, return the snapshot."""
        result = await asyncio.to_thread(self.claim, inst, drop_previous=False)
        generation = result["generation"]
        previous = result["evicted"]
        if previous is not None:
            handed = result["fast_release"] or await self._await_handover(
                previous, self._handover_wait_s, generation=generation,
            )
            if handed:
                await asyncio.sleep(self._handover_settle_s)
        # Fence post-await socket eviction and snapshot reads by the claim's generation so an A->B->C race
        # cannot let B's delayed completion evict C's sockets.
        self.drop_sockets(inst, expected_generation=generation)
        reply = {k: v for k, v in result.items() if k != "state"}
        reply["snapshot"] = self.claim_snapshot(inst, expected_generation=generation)
        return reply

    def save_state(self, inst: str, payload: Mapping[str, Any], *, final: bool = True) -> bool:
        """Persist a validated <=2 MiB state snapshot from the owner, or a final one from the handing-over predecessor."""
        clean = _validate_inst(inst)
        stored = {**dict(payload), "inst": clean, "at": int(time.time())}
        _validate_state_payload(stored)
        with self._lock:
            holder = self._lease.snapshot().holder
            is_holder = holder is not None and holder.holder_id == clean
            predecessor = final and self._handover_from == clean and self._clock() <= self._handover_until
            if not (is_holder or predecessor):
                return False
            self._state_payload = stored
            if self._handover_from == clean:
                self._handover_from = None
                self._handover_until = 0.0
                self._handover_completed_gen = self._handover_gen
            self._persist_locked()
            if predecessor:
                self._notify_handover_locked(clean)
            return True

    def mark_released(self, inst: str) -> None:
        """Record a release notice (30 s window) so a successor's claim skips the handover wait.

        Ownership and the instance's sockets are untouched: a page that reloads itself
        announces the release and then reconnects with the same id.
        """
        clean = _validate_inst(inst)
        with self._lock:
            now = self._clock()
            self._released_at = {k: t for k, t in self._released_at.items() if now - t <= self._recent_release_s}
            self._released_at[clean] = now
            if self._handover_from == clean:
                self._handover_from = None
                self._handover_until = 0.0
                self._handover_completed_gen = self._handover_gen
            self._notify_handover_locked(clean)

    async def wait_for_owner_change(self, inst: str, timeout_s: float = 25.0) -> bool:
        """Wait until another instance owns code-server; return True when inst is displaced.

        An unclaimed layer (no owner, e.g. after a release) keeps the wait pending, so a
        long-polling page never spins while nobody owns the layer.
        """
        clean = _validate_inst(inst)
        if timeout_s < 0:
            raise ValueError("timeout_s must be nonnegative.")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            remaining = deadline - loop.time()
            woke = await self._await_waiter(
                self._waiters, clean, remaining, lambda: True if self.is_displaced(clean) else None,
            )
            if self.is_displaced(clean) or not woke or deadline <= loop.time():
                return self.is_displaced(clean)


def _poll_timeout(raw: str | None) -> float:
    if raw is None or not raw.strip():
        return OWNER_POLL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("timeout must be a number of seconds.") from None
    if value != value:
        raise ValueError("timeout must be a number of seconds.")
    return min(max(value, 0.05), 30.0)


async def owner_query(owner: CodeOwnerService, inst: str | None, *, now: bool = False,
                      timeout: str | None = None) -> dict[str, Any]:
    """Serve the legacy ``GET …/code/owner?inst=`` long poll; ValueError (HTTP 400) on a missing or bad inst."""
    if not inst:
        raise ValueError("inst is required.")
    owner.owner_status(inst)
    if not now:
        await owner.wait_for_owner_change(inst, timeout_s=_poll_timeout(timeout))
    return owner.owner_status(inst)


async def serve_owner_long_poll(handler: Any, owner: CodeOwnerService) -> dict[str, Any] | None:
    """Run one cancellable code-owner long poll bound to ``handler._wait_task``; None if cancelled."""
    from tornado import web

    handler._wait_task = asyncio.ensure_future(owner_query(
        owner,
        handler.get_query_argument("inst", None),
        now=handler.get_query_argument("now", "") == "1",
        timeout=handler.get_query_argument("timeout", None),
    ))
    try:
        return await handler._wait_task
    except asyncio.CancelledError:
        return None
    except ValueError:
        raise web.HTTPError(400) from None


def cancel_owner_long_poll(handler: Any) -> None:
    """Cancel an in-flight owner long poll registered on ``handler._wait_task``."""
    task = getattr(handler, "_wait_task", None)
    if task is not None and not task.done():
        task.cancel()
