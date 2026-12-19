"""Terminal-side HTTP routes: window strip, sessions, systerm panel, refit, links and math."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from tornado import web

from mpcore.fs import resolve_within_root
from mpworkspace.handler_base import WORK_TIMEOUT, BaseHandler
from mpworkspace.tmux_ops import PanelRejected, TmuxWorkspaceOps
from mpworkspace.terminal_ws import TerminalSocketHandler
from mpworkspace.ui_text import ui_text
from mpworkspace.web_links import WEB_LINK_DEADLINE_SECONDS

_SAME_PAGE_SITES = (None, "same-origin", "none")
_MATH_SINCE_MAX = 128  # /api/term/math "since" stamps are "<size>-<mtime_ns>"; anything longer is not ours
_MATH_KNOWN_MAX = 64  # cap on per-sid stamp entries accepted by /api/term/math {all: true}


class _OpsHandler(BaseHandler):
    @property
    def ops(self) -> TmuxWorkspaceOps:
        return self.settings["workspace_tmux_ops"]

    def _reply(self, reply: tuple[int, dict[str, Any]]) -> None:
        status, payload = reply
        self.set_status(status)
        self.write(payload)

    def _payload(self) -> dict[str, Any]:
        payload = self._json() if self._body else {}
        if not isinstance(payload, dict):
            raise web.HTTPError(400)
        return payload

    def _same_page_only(self) -> bool:
        if self.request.headers.get("Sec-Fetch-Site") in _SAME_PAGE_SITES:
            return True
        self.set_status(403)
        self.write({"ok": False, "why": "cross_site"})
        return False


class TmuxWindowsHandler(_OpsHandler):
    async def get(self) -> None:
        self._reply(await self._run(self.ops.list_windows))


class TmuxSelectHandler(_OpsHandler):
    async def post(self) -> None:
        payload = self._payload()
        index = payload.get("i", payload.get("index"))
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            self.set_status(400)
            self.write({"error": ui_text("term.tmux.bad_index")})
            return
        self._reply(await self._run(self.ops.select_window, index))


class TmuxMenuHandler(_OpsHandler):
    async def post(self) -> None:
        self._reply(await self._run(self.ops.open_menu))


class TmuxCompactHandler(_OpsHandler):
    async def post(self) -> None:
        self._reply(await self._run(self.ops.compact_windows))


class TmuxWatchHandler(_OpsHandler):
    """SSE stream of real-time tmux window snapshots backed by ``TmuxWorkspaceOps``."""

    _release: Any = None

    async def get(self) -> None:
        raw_id = self.request.headers.get("Last-Event-ID")
        cursor = raw_id if raw_id is not None else self.get_query_argument("after", None)
        try:
            after = int(cursor) if cursor is not None else None
        except ValueError:
            raise web.HTTPError(400) from None
        loop = asyncio.get_running_loop()
        await self._run(self.ops.ensure_watch_snapshot)
        try:
            subscription, release = self.ops.subscribe_windows_watch(loop=loop, after_seq=after)
        except RuntimeError:
            raise web.HTTPError(503) from None
        self._release = release
        self.set_header("Cache-Control", "no-cache")
        try:
            await self._stream_watch(subscription)
        finally:
            release()
            self._release = None

    def on_connection_close(self) -> None:
        if self._release is not None:
            self._release()
            self._release = None
        super().on_connection_close()


class SessionsListHandler(_OpsHandler):
    async def get(self) -> None:
        try:
            self.write(await self._run(self.ops.list_sessions))
        except web.HTTPError:
            self.write({"projects": []})


class SessionNewHandler(_OpsHandler):
    _json_errors = True

    async def post(self) -> None:
        if not self._same_page_only():
            return
        try:
            payload = self._json()
        except web.HTTPError:
            self._reply((400, {"ok": False, "why": "bad_json"}))
            return
        if not isinstance(payload, dict) or set(payload) != {"rel"}:
            self._reply((400, {"ok": False, "why": "bad_params"}))
            return
        self._reply(await self._run(self.ops.start_session, payload["rel"]))


class SessionReattachHandler(_OpsHandler):
    async def post(self) -> None:
        if not self._same_page_only():
            return
        try:
            payload = self._json() if self._body else {}
        except web.HTTPError:
            self._reply((400, {"ok": False, "why": "bad_json"}))
            return
        if not isinstance(payload, dict):
            self._reply((400, {"ok": False, "why": "bad_params"}))
            return
        self._reply(await self._run(self.ops.reattach_session, payload.get("rel"), payload.get("sid")))


class SystermPanelHandler(_OpsHandler):
    """Loopback claude-select asks this page to open/close/toggle its split shell (HMAC-signed)."""

    _body_limit = 64 * 1024

    def _reject(self, status: int, why: str) -> None:
        self.set_status(status)
        self.write({"ok": False, "delivered": 0, "error": why})

    async def post(self) -> None:
        try:
            action, client_pid, now = self.ops.verify_systerm_panel_request(
                self.request.headers, bytes(self._body), remote_ip=self.request.remote_ip or "",
                serve_entrance=bool(self.settings.get("serve_entrance")),
            )
        except PanelRejected as exc:
            self._reject(exc.status, exc.why)
            return
        owner = await self._run(self.ops.panel_owner, client_pid)
        if owner is None:
            self._reject(404, "not_this_page")
            return
        if owner == "sys" and action != "close":
            self._reject(400, "split_can_only_close")
            return
        delivered = 0
        for handler in list(self.settings["workspace_sockets"].values()):
            if isinstance(handler, TerminalSocketHandler) and handler.channel == owner:
                delivered += int(handler.send_panel(action, int(now)))
        self.write({"ok": delivered > 0, "delivered": delivered})


class SystermResetHandler(_OpsHandler):
    async def post(self) -> None:
        result = await self._run(self.ops.reset_systerm)
        if not result.get("ok"):
            self.set_status(502)
        self.write(result)


class RefitHandler(_OpsHandler):
    async def post(self) -> None:
        try:
            payload = self._payload()
        except web.HTTPError:
            self.set_status(400)
            self.write({"error": "bad_json"})
            return
        before = payload.get("before") if isinstance(payload.get("before"), dict) else {}
        after = payload.get("after") if isinstance(payload.get("after"), dict) else {}
        self._reply(await self._run(self.ops.refit_clients, before, after))


class TermFileHandler(_OpsHandler):
    async def post(self) -> None:
        try:
            payload = self._payload()
        except web.HTTPError:
            self._reply((403, {"detail": ui_text("term.link.invalid")}))
            return
        # A web link is downloaded (up to 60 s by legacy rule); path links resolve in milliseconds.
        timeout = WEB_LINK_DEADLINE_SECONDS + 20 if payload.get("url") is not None else WORK_TIMEOUT
        self._reply(await self._run(self.ops.resolve_term_link, payload, timeout=timeout))


class TermMathHandler(_OpsHandler):
    """Assistant text sources for the session shown in the web terminal (same-page requests only)."""

    async def post(self) -> None:
        if self.request.headers.get("Sec-Fetch-Site") not in _SAME_PAGE_SITES:
            self.set_status(403)
            self.write({"detail": ui_text("term.same_page_only")})
            return
        payload = self._payload()
        if payload.get("all") is True:
            known_raw = payload.get("known")
            if known_raw is None:
                known: dict[str, str] = {}
            elif isinstance(known_raw, dict) and len(known_raw) <= _MATH_KNOWN_MAX:
                known = {}
                for k, v in known_raw.items():
                    if (not isinstance(k, str) or not isinstance(v, str)
                            or len(k) > _MATH_SINCE_MAX or len(v) > _MATH_SINCE_MAX):
                        raise web.HTTPError(400)
                    known[k] = v
            else:
                raise web.HTTPError(400)
            self.write(await self._run(self.ops.term_math_sources_all, known))
            return
        since = payload.get("since")
        if since is None:
            since = ""
        elif not isinstance(since, str) or len(since) > _MATH_SINCE_MAX:
            raise web.HTTPError(400)
        target: Path | None = None
        transcript = payload.get("transcript_path")
        if transcript is not None:
            if not isinstance(transcript, str):
                raise web.HTTPError(400)
            target = await self._run(resolve_within_root, self.ops.sessions_root, transcript)
        self.write(await self._run(self.ops.term_math_source, target, since))


def terminal_routes() -> list[tuple]:
    """Return the terminal HTTP and WebSocket route specs mounted by create_workspace_app."""
    return [
        (r"/api/tmux/windows/?", TmuxWindowsHandler),
        (r"/api/tmux/watch/?", TmuxWatchHandler),
        (r"/api/tmux/select/?", TmuxSelectHandler),
        (r"/api/tmux/menu/?", TmuxMenuHandler),
        (r"/api/tmux/compact/?", TmuxCompactHandler),
        (r"/api/sessions/?", SessionsListHandler),
        (r"/api/sessions/new/?", SessionNewHandler),
        (r"/api/sessions/reattach/?", SessionReattachHandler),
        (r"/api/systerm/panel/?", SystermPanelHandler),
        (r"/api/systerm/reset/?", SystermResetHandler),
        (r"/api/refit/?", RefitHandler),
        (r"/api/term/file/?", TermFileHandler),
        (r"/api/term/math/?", TermMathHandler),
        (r"/ws/?", TerminalSocketHandler, {"channel": "main"}),
        (r"/ws/sys/?", TerminalSocketHandler, {"channel": "sys"}),
    ]
