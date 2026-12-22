"""Terminal-side HTTP routes: window strip, sessions, systerm panel, refit, links and math."""

from __future__ import annotations

from functools import partial

import asyncio
from pathlib import Path
from typing import Any

from tornado import web

from mpcore.fs import resolve_within_root
from mpworkspace.handler_base import WORK_TIMEOUT, BaseHandler, json_route, parse_sse_cursor
from mpworkspace.tmux_ops import PanelRejected, TmuxWorkspaceOps
from mpworkspace.terminal_ws import TerminalSocketHandler
from mpworkspace.ui_text import ui_text
from mpworkspace.web_links import WEB_LINK_DEADLINE_SECONDS

_SAME_PAGE_SITES = (None, "same-origin", "none")
_MATH_SINCE_MAX = 128  # /api/term/math "since" stamps are "<size>-<mtime_ns>"; anything longer is not ours
_MATH_KNOWN_MAX = 64  # cap on per-sid stamp entries accepted by /api/term/math {all: true}


def _ops(h: BaseHandler) -> TmuxWorkspaceOps:
    return h.settings["workspace_tmux_ops"]


def _obj_payload(h: BaseHandler) -> dict[str, Any]:
    payload = h._json() if h._body else {}
    if not isinstance(payload, dict):
        raise web.HTTPError(400)
    return payload


def _same_page(h: BaseHandler) -> bool:
    return h.request.headers.get("Sec-Fetch-Site") in _SAME_PAGE_SITES


async def _post_tmux_select(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    payload = _obj_payload(h)
    index = payload.get("i", payload.get("index"))
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        return 400, {"error": ui_text("term.tmux.bad_index")}
    return await h._run(_ops(h).select_window, index)


async def _get_tmux_watch(h: BaseHandler) -> None:
    after = parse_sse_cursor(h)
    ops = _ops(h)
    await h._run(ops.ensure_watch_snapshot)
    try:
        subscription, release = ops.subscribe_windows_watch(loop=asyncio.get_running_loop(), after_seq=after)
    except RuntimeError:
        raise web.HTTPError(503) from None
    await h._stream_watch(subscription, cache_control="no-cache", release=release)


async def _get_sessions(h: BaseHandler) -> dict[str, Any]:
    try:
        return await h._run(_ops(h).list_sessions)
    except web.HTTPError:
        return {"projects": []}


async def _post_session_new(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    if not _same_page(h):
        return 403, {"ok": False, "why": "cross_site"}
    try:
        payload = h._json()
    except web.HTTPError:
        return 400, {"ok": False, "why": "bad_json"}
    if not isinstance(payload, dict) or set(payload) != {"rel"}:
        return 400, {"ok": False, "why": "bad_params"}
    return await h._run(_ops(h).open_session, payload["rel"])


async def _post_session_reattach(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    if not _same_page(h):
        return 403, {"ok": False, "why": "cross_site"}
    try:
        payload = h._json() if h._body else {}
    except web.HTTPError:
        return 400, {"ok": False, "why": "bad_json"}
    if not isinstance(payload, dict):
        return 400, {"ok": False, "why": "bad_params"}
    return await h._run(partial(_ops(h).open_session, resume=True), payload.get("rel"), payload.get("sid"))


async def _post_systerm_panel(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    ops = _ops(h)
    try:
        action, client_pid, now = ops.verify_systerm_panel_request(
            h.request.headers, bytes(h._body), remote_ip=h.request.remote_ip or "",
            serve_entrance=bool(h.settings.get("serve_entrance")),
        )
    except PanelRejected as exc:
        return exc.status, {"ok": False, "delivered": 0, "error": exc.why}
    owner = await h._run(ops.panel_owner, client_pid)
    if owner is None:
        return 404, {"ok": False, "delivered": 0, "error": "not_this_page"}
    if owner == "sys" and action != "close":
        return 400, {"ok": False, "delivered": 0, "error": "split_can_only_close"}
    delivered = sum(
        int(handler.send_panel(action, int(now)))
        for handler in list(h.settings["workspace_sockets"].values())
        if isinstance(handler, TerminalSocketHandler) and handler.channel == owner
    )
    return 200, {"ok": delivered > 0, "delivered": delivered}


async def _post_systerm_reset(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    result = await h._run(_ops(h).reset_systerm)
    return (200 if result.get("ok") else 502), result


async def _post_refit(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    try:
        payload = _obj_payload(h)
    except web.HTTPError:
        return 400, {"error": "bad_json"}
    before = payload.get("before") if isinstance(payload.get("before"), dict) else {}
    after = payload.get("after") if isinstance(payload.get("after"), dict) else {}
    return await h._run(_ops(h).refit_clients, before, after)


async def _post_term_file(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    try:
        payload = _obj_payload(h)
    except web.HTTPError:
        return 403, {"detail": ui_text("term.link.invalid")}
    timeout = WEB_LINK_DEADLINE_SECONDS + 20 if payload.get("url") is not None else WORK_TIMEOUT
    return await h._run(_ops(h).resolve_term_link, payload, timeout=timeout)


async def _post_term_math(h: BaseHandler) -> Any:
    if not _same_page(h):
        return 403, {"detail": ui_text("term.same_page_only")}
    payload = _obj_payload(h)
    ops = _ops(h)
    if payload.get("all") is True:
        known_raw = payload.get("known")
        if known_raw is None:
            known: dict[str, str] = {}
        elif isinstance(known_raw, dict) and len(known_raw) <= _MATH_KNOWN_MAX and all(
            isinstance(k, str) and isinstance(v, str) and len(k) <= _MATH_SINCE_MAX and len(v) <= _MATH_SINCE_MAX
            for k, v in known_raw.items()
        ):
            known = dict(known_raw)
        else:
            raise web.HTTPError(400)
        return await h._run(ops.term_math_sources_all, known)
    since = "" if payload.get("since") is None else payload.get("since")
    if not isinstance(since, str) or len(since) > _MATH_SINCE_MAX:
        raise web.HTTPError(400)
    transcript = payload.get("transcript_path")
    if transcript is not None and not isinstance(transcript, str):
        raise web.HTTPError(400)
    target = await h._run(resolve_within_root, ops.sessions_root, transcript) if transcript is not None else None
    return await h._run(ops.term_math_source, target, since)


TmuxWindowsHandler = json_route(BaseHandler, get=lambda h: h._run(_ops(h).list_windows), name="TmuxWindowsHandler")
TmuxWatchHandler = json_route(BaseHandler, get=_get_tmux_watch, name="TmuxWatchHandler")
TmuxSelectHandler = json_route(BaseHandler, post=_post_tmux_select, name="TmuxSelectHandler")
TmuxMenuHandler = json_route(BaseHandler, post=lambda h: h._run(_ops(h).open_menu), name="TmuxMenuHandler")
TmuxCompactHandler = json_route(BaseHandler, post=lambda h: h._run(_ops(h).compact_windows), name="TmuxCompactHandler")
SessionsListHandler = json_route(BaseHandler, get=_get_sessions, name="SessionsListHandler")
SessionNewHandler = json_route(BaseHandler, post=_post_session_new, json_errors=True, name="SessionNewHandler")
SessionReattachHandler = json_route(BaseHandler, post=_post_session_reattach, name="SessionReattachHandler")
SystermPanelHandler = json_route(BaseHandler, post=_post_systerm_panel, body_limit=64 * 1024, name="SystermPanelHandler")
SystermResetHandler = json_route(BaseHandler, post=_post_systerm_reset, name="SystermResetHandler")
RefitHandler = json_route(BaseHandler, post=_post_refit, name="RefitHandler")
TermFileHandler = json_route(BaseHandler, post=_post_term_file, name="TermFileHandler")
TermMathHandler = json_route(BaseHandler, post=_post_term_math, name="TermMathHandler")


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
