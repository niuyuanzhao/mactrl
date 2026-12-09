"""Terminal WebSocket handler speaking the terminado JSON-array wire protocol.

Server → client: ``["setup", {}]``, ``["stdout", text]`` (coalesced per 16 ms frame),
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
from typing import Any
from uuid import uuid4

from tornado import websocket

from mpcore.http_guard import check_ws_origin
from mpcore.lease import LeaseGrant, LeaseRejectedError
from mpworkspace.handler_base import WORK_TIMEOUT, BaseHandler
from mpworkspace.pty_bridge import PtyTerminalService
from mpworkspace.ui_text import ui_text

COALESCE_SECONDS = 0.016
_EXIT_WAIT_STEPS = 25


class TerminalSocketHandler(websocket.WebSocketHandler, BaseHandler):
    """Fence terminal frames by the lease generation of the upgraded socket."""

    _grant: LeaseGrant | None = None
    _loop: asyncio.AbstractEventLoop | None = None
    _flush_handle: asyncio.TimerHandle | None = None
    _restarting = False

    def initialize(self, channel) -> None:
        self._channel = channel
        self._client_id = uuid4().hex
        self._terminal = self.settings["workspace_terminal"]
        self._sockets = self.settings["workspace_sockets"]
        self._pending: list[str] = []
        self._paste_lock = asyncio.Lock()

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
        try:
            return check_ws_origin(self.request.headers, self.settings["workspace_ingress"].allowed_origins).allowed
        except ValueError:
            return False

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
            self.write_message(json.dumps(frame), binary=False)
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
        if not self._pending:
            return
        text = "".join(self._pending)
        self._pending = []
        if self._owner():
            self._send(["stdout", text])

    def _queue_output(self, chunk: str) -> None:
        if not chunk or self._grant is None or self._restarting:
            return
        self._pending.append(chunk)
        if self._flush_handle is None and self._loop is not None:
            self._flush_handle = self._loop.call_later(COALESCE_SECONDS, self._flush)

    def _cancel_flush(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None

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
            self._terminal.attach(self._channel, self._client_id, self._grant.generation)
            self._send(["setup", {}])
            if isinstance(self._terminal, PtyTerminalService):
                replay = self._terminal.bind_output(
                    self._channel, self._client_id, self._grant.generation, self._on_pty_output,
                    on_eof=self._on_pty_eof,
                )
                if replay:
                    self._pending.append(replay)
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

    async def on_message(self, message: str | bytes) -> None:
        if not self._owner():
            return
        terminal = self._terminal
        generation = self._grant.generation
        if not isinstance(terminal, PtyTerminalService):
            self._send(["stdout", message.decode("utf-8", "replace") if isinstance(message, bytes) else message])
            return
        if isinstance(message, bytes):
            terminal.send_input(self._channel, self._client_id, generation, message)
            return
        try:
            parsed = json.loads(message)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], str):
            kind = parsed[0]
            if kind == "stdin" and len(parsed) >= 2 and isinstance(parsed[1], str):
                terminal.send_input(self._channel, self._client_id, generation, parsed[1])
            elif kind == "set_size" and len(parsed) >= 3 and type(parsed[1]) is int and type(parsed[2]) is int:
                terminal.resize(self._channel, self._client_id, generation, parsed[1], parsed[2])
            elif kind == "paste" and len(parsed) >= 2:
                await self._paste(parsed[1])
            elif kind == "selection_release" and self._channel == "sys":
                terminal.release_sys_selection(self._client_id, generation)
            return
        if isinstance(parsed, dict):
            kind = parsed.get("type")
            if kind == "input" and isinstance(parsed.get("data"), str):
                terminal.send_input(self._channel, self._client_id, generation, parsed["data"])
            elif kind == "resize" and type(parsed.get("rows")) is int and type(parsed.get("cols")) is int:
                terminal.resize(self._channel, self._client_id, generation, parsed["rows"], parsed["cols"])
            elif kind == "paste":
                await self._paste(parsed.get("data"))
            elif kind == "selection_release" and self._channel == "sys":
                terminal.release_sys_selection(self._client_id, generation)
            return
        terminal.send_input(self._channel, self._client_id, generation, message)

    def close_for_restart(self) -> None:
        """Close with 1001 so the page reconnects to the surviving tmux session after a restart."""
        self._restarting = True
        self._cancel_flush()
        self._pending = []
        self.close(code=1001, reason="restarting")

    def on_close(self) -> None:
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
