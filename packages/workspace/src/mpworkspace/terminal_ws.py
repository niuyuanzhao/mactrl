"""Terminal WebSocket handler speaking the terminado JSON-array wire protocol.

Server → client: ``["setup", {}]``, ``["stdout", text]`` (DEC 2026 sync-frame aware coalescing),
``["disconnect", 1, rc]`` when the PTY exits, ``["panel", action, ts]`` for systerm panel
requests, ``["paste_local"]`` when tmux cannot paste, ``["selection_error", message]``.
Client → server: ``["stdin", text]``, ``["set_size", rows, cols, ...]``, ``["paste", text]``,
``["selection_release"]``. Typed dict frames and raw text/bytes are accepted as aliases.
Close codes: 4403 bad or missing Origin, 4401 unauthenticated, 4409 taken over / passive refusal,
1001 server restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from uuid import uuid4

from tornado import websocket

from mpcore.lease import LeaseGrant, LeaseRejectedError
from mpworkspace.handler_base import WORK_TIMEOUT, BaseHandler, check_ws_origin_allowed
from mpworkspace.pty_bridge import PtyTerminalService, iter_dec_private_modes
from mpworkspace.ui_text import ui_text

COALESCE_SECONDS = 0.004
SYNC_MAX_WAIT_SECONDS = 0.032
_IMMEDIATE_FLUSH_CHARS = 65_536
_MAX_SYNC_PENDING_CHARS = 262_144
_SYNC_TAIL_MAX_CHARS = 24
_EXIT_WAIT_STEPS = 25
_LOG = logging.getLogger(__name__)


def scan_sync_output_state(
    chunk: str,
    *,
    in_sync: bool = False,
    tail: str = "",
) -> tuple[bool, bool, str]:
    """Track DEC private mode 2026 (synchronized output) across chunk boundaries."""
    events, next_tail = iter_dec_private_modes(chunk, tail, max_tail=_SYNC_TAIL_MAX_CHARS)
    saw_end = False
    for params, flag in events:
        if "2026" in params:
            in_sync = flag == "h"
            if not in_sync:
                saw_end = True
    return in_sync, saw_end, next_tail


def _parse_client_action(message: str | bytes) -> tuple[str, Any]:
    """Project legacy array, typed dict, or raw text/bytes WS frames into ``(action, arg)``."""
    if isinstance(message, bytes):
        return "input", message
    try:
        parsed = json.loads(message)
    except ValueError:
        return "input", message
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], str):
        kind = parsed[0]
        if kind == "stdin" and len(parsed) >= 2 and isinstance(parsed[1], str):
            return "input", parsed[1]
        if kind == "set_size" and len(parsed) >= 3 and type(parsed[1]) is int and type(parsed[2]) is int:
            return "resize", (parsed[1], parsed[2])
        if kind == "paste" and len(parsed) >= 2:
            return "paste", parsed[1]
        if kind == "selection_release":
            return "selection_release", None
        return "ignore", None
    if isinstance(parsed, dict):
        kind = parsed.get("type")
        if kind == "input" and isinstance(parsed.get("data"), str):
            return "input", parsed["data"]
        if kind == "resize" and type(parsed.get("rows")) is int and type(parsed.get("cols")) is int:
            return "resize", (parsed["rows"], parsed["cols"])
        if kind == "paste":
            return "paste", parsed.get("data")
        if kind == "selection_release":
            return "selection_release", None
        return "ignore", None
    return "input", message


class TerminalSocketHandler(websocket.WebSocketHandler, BaseHandler):
    """Fence terminal frames by the lease generation of the upgraded socket."""

    _grant: LeaseGrant | None = None
    _loop: asyncio.AbstractEventLoop | None = None
    _flush_handle: asyncio.TimerHandle | None = None
    _flush_is_sync_wait = False
    _restarting = False

    def initialize(self, channel) -> None:
        self._channel = channel
        self._client_id = uuid4().hex
        self._terminal = self.settings["workspace_terminal"]
        self._sockets = self.settings["workspace_sockets"]
        self._pending: list[str] = []
        self._pending_chars = 0
        self._in_sync_frame = False
        self._sync_tail = ""
        self._paste_lock = asyncio.Lock()
        self._paste_tasks: set[asyncio.Task[None]] = set()

    def get_compression_options(self) -> dict[str, Any]:
        """Enable fast RFC 7692 permessage-deflate when negotiated by the browser."""
        return {"compression_level": 1, "mem_level": 5}

    @property
    def channel(self) -> str:
        """Return the terminal channel ('main' or 'sys') this socket serves."""
        return self._channel

    async def _admit(self) -> bool:
        # Origin and identity are decided in open(), so the page receives the legacy close codes
        # (4403 bad origin, 4401 unauthenticated) instead of an opaque handshake failure.
        return True

    def check_origin(self, origin: str) -> bool:
        return True

    def _origin_allowed(self) -> bool:
        return check_ws_origin_allowed(self.request.headers, self.settings["workspace_ingress"].allowed_origins)

    @property
    def entrance(self) -> str:
        """Which listener carried this socket: 'serve' (tailscale serve entrance) or 'local'."""
        return "serve" if self.settings.get("serve_entrance") else "local"

    def _owner(self) -> bool:
        return self._grant is not None and self._terminal.verify_owner(
            self._channel, self._client_id, self._grant.generation)

    def _send(self, frame: list[Any]) -> bool:
        if self.ws_connection is None or self.ws_connection.is_closing():
            return False
        try:
            self.write_message(json.dumps(frame, ensure_ascii=False), binary=False)
        except websocket.WebSocketClosedError:
            return False
        return True

    def send_panel(self, action: str, ts: int) -> bool:
        """Deliver a systerm panel instruction to this page."""
        return self._owner() and self._send(["panel", action, ts])

    def _evict(self, grant: LeaseGrant) -> None:
        previous = self._sockets.get(grant.holder_id)
        if previous is not None:
            previous.close(code=4409, reason="Terminal taken over.")

    def _flush(self) -> None:
        self._flush_handle = None
        self._flush_is_sync_wait = False
        if not self._pending:
            return
        text = "".join(self._pending)
        self._pending = []
        self._pending_chars = 0
        if self._owner():
            self._send(["stdout", text])

    def _arm_flush(self, delay: float, *, sync_wait: bool) -> None:
        if self._loop is None:
            return
        self._cancel_flush()
        self._flush_is_sync_wait = sync_wait
        self._flush_handle = self._loop.call_later(delay, self._flush)

    def _queue_output(self, chunk: str) -> None:
        if not chunk or self._grant is None or self._restarting:
            return
        self._pending.append(chunk)
        self._pending_chars += len(chunk)
        self._in_sync_frame, saw_sync_end, self._sync_tail = scan_sync_output_state(
            chunk, in_sync=self._in_sync_frame, tail=self._sync_tail,
        )
        if self._in_sync_frame:
            if self._pending_chars >= _MAX_SYNC_PENDING_CHARS:
                self._cancel_flush()
                self._flush()
            elif self._flush_handle is None or not self._flush_is_sync_wait:
                self._arm_flush(SYNC_MAX_WAIT_SECONDS, sync_wait=True)
            return
        if saw_sync_end or self._pending_chars >= _IMMEDIATE_FLUSH_CHARS:
            self._cancel_flush()
            self._flush()
            return
        if self._flush_handle is None:
            self._arm_flush(COALESCE_SECONDS, sync_wait=False)

    def _cancel_flush(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        self._flush_is_sync_wait = False

    async def _push_disconnect(self) -> None:
        if self._grant is None or self._restarting or not self._owner():
            return
        self._cancel_flush()
        self._flush()
        rc = None
        session = self._terminal.session_for(self._channel)
        for _ in range(_EXIT_WAIT_STEPS):
            rc = session.exit_code() if session is not None else None
            if rc is not None:
                break
            await asyncio.sleep(0.02)
        self._send(["disconnect", 1] if rc is None else ["disconnect", 1, rc])
        self.close()

    def _on_pty_output(self, chunk: str) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._queue_output, chunk)
        except RuntimeError:
            return

    def _on_pty_eof(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._push_disconnect()))
        except RuntimeError:
            return

    async def open(self) -> None:
        if not self._origin_allowed():
            self.close(code=4403, reason="bad origin")
            return
        if not self.settings["workspace_auth"].identify(self):
            self.close(code=4401, reason="unauthorized")
            return
        try:
            self._grant, _ = self._terminal.connect(
                self._channel, self._client_id,
                passive=self.get_query_argument("passive", "0") == "1", on_evict=self._evict,
            )
        except LeaseRejectedError:
            self.close(code=4409, reason="Terminal already held.")
            return
        self._sockets[self._client_id] = self
        self._loop = asyncio.get_running_loop()
        try:
            self.set_nodelay(True)
        except Exception:
            pass
        try:
            self._terminal.attach(self._channel, self._client_id, self._grant.generation)
            self._send(["setup", {}])
            if isinstance(self._terminal, PtyTerminalService):
                replay = self._terminal.bind_output(
                    self._channel, self._client_id, self._grant.generation, self._on_pty_output,
                    on_eof=self._on_pty_eof,
                )
                if replay:
                    self._pending.append(replay)
                    self._pending_chars += len(replay)
                    self._flush()
        except BaseException:
            self._release()
            raise
        if self._channel == "sys" and isinstance(self._terminal, PtyTerminalService):
            await self.settings["workspace_pool"].submit(
                self._terminal.init_sys_selection, self._client_id, self._grant.generation, timeout=WORK_TIMEOUT,
            )

    def _release(self) -> None:
        self._sockets.pop(self._client_id, None)
        grant, self._grant = self._grant, None
        if grant is None:
            return
        if isinstance(self._terminal, PtyTerminalService):
            self._terminal.detach_output(self._channel, self._client_id, grant.generation)
        self._terminal.disconnect(self._channel, self._client_id, grant.generation)

    async def _paste(self, text: Any) -> None:
        if not isinstance(text, str) or not text or self._grant is None:
            return
        pool = self.settings["workspace_pool"]
        generation = self._grant.generation
        async with self._paste_lock:
            if self._channel == "sys":
                acked = await pool.submit(self._terminal.ack_sys_selection, self._client_id, generation,
                                          timeout=WORK_TIMEOUT)
                if not acked:
                    self._send(["selection_error", ui_text("term.selection.release_failed")])
                    return
            session = self._terminal.session_for(self._channel)
            if session is None or not self._owner():
                return
            ops = self.settings["workspace_tmux_ops"]
            pasted = await pool.submit(ops.tmux_paste, session.pid, text, timeout=WORK_TIMEOUT + 5)
            if not pasted:
                self._send(["paste_local"])

    def _paste_done(self, task: asyncio.Task[None]) -> None:
        self._paste_tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            _LOG.warning("Terminal paste failed (%s).", type(exc).__name__)

    async def on_message(self, message: str | bytes) -> None:
        if not self._owner():
            return
        terminal = self._terminal
        generation = self._grant.generation
        if not isinstance(terminal, PtyTerminalService):
            self._send(["stdout", message.decode("utf-8", "replace") if isinstance(message, bytes) else message])
            return
        action, arg = _parse_client_action(message)
        if action == "input":
            terminal.send_input(self._channel, self._client_id, generation, arg)
        elif action == "resize":
            terminal.resize(self._channel, self._client_id, generation, arg[0], arg[1])
        elif action == "paste":
            # Tasks start in receive order; the fair lock holds that order across tmux awaits.
            task = asyncio.create_task(self._paste(arg))
            self._paste_tasks.add(task)
            task.add_done_callback(self._paste_done)
        elif action == "selection_release" and self._channel == "sys":
            terminal.release_sys_selection(self._client_id, generation)

    def close_for_restart(self) -> None:
        """Close with 1001 so the page reconnects to the surviving tmux session after a restart."""
        self._restarting = True
        self._cancel_flush()
        self._pending = []
        self.close(code=1001, reason="restarting")

    def on_close(self) -> None:
        for task in self._paste_tasks:
            task.cancel()
        self._cancel_flush()
        self._pending = []
        self._release()


def close_terminal_sockets_for_restart(sockets: dict[str, TerminalSocketHandler]) -> int:
    """Close every live terminal socket with 1001 'restarting'; return how many were closed."""
    closed = 0
    for handler in list(sockets.values()):
        try:
            handler.close_for_restart()
            closed += 1
        except websocket.WebSocketClosedError:
            continue
    return closed
