"""Let an agent put things on the user's open workspace pages, and learn what really got shown.

A request goes out on the reading watch stream every page already listens to. Each page answers with
what it did, so the result names the devices that displayed something instead of assuming it. The last
``show`` stays available for a while: a page that was hidden, asleep or closed picks it up when the
user comes back to it.

Page contract:

- stream payload ``{kind: "ui", id, op: "show"|"state"|"go", ...}``; ``show`` carries ``rel``, ``name``
  and optional ``page``/``line``, ``go`` carries ``view``.
- ``POST /api/ui/reply`` with :class:`UiReply`. A page answers once with ``done: false`` on receipt and
  once with ``done: true`` when the outcome is known.
- ``GET /api/ui/pending?surface=<id>`` returns ``{show: {id, op, rel, name, ...} | null}``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
import secrets
import time
from typing import Annotated, Any, Final, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field, StringConstraints, ValidationError

from mpcompute.mcp_http import mcp_http_handler
from mpworkspace.handler_base import BaseHandler, StrictRequest, json_route
from mpworkspace.reading import ReadingService

SERVER_NAME: Final = "webui"
INSTRUCTIONS: Final = (
    "The user's browser workspace (the WebUI), which they keep open on a phone, a tablet or another computer. "
    "They are usually NOT sitting at this Mac: `open`, Preview.app and anything else that appears on the Mac's own screen "
    "reaches nobody. Whenever the user should look at an image, a PDF, a document or a source file, call `show`. "
    "Say that something is on their screen only for the devices the result lists under `shown_on`."
)
VIEWS: Final = ("terminal", "files", "preview", "explainer")
_View = Literal["terminal", "files", "preview", "explainer"]
_Text = Annotated[str, StringConstraints(max_length=1024)]
_Id = Annotated[str, StringConstraints(min_length=1, max_length=64)]

ACK_SECONDS: Final = 1.5
STATE_SECONDS: Final = 2.0
SHOW_SECONDS: Final = 10.0
PENDING_SECONDS: Final = 30 * 60.0
# A page nobody touched for longer than this may be an unattended monitor.
ATTENDED_SECONDS: Final = 120.0
MAX_PATHS: Final = 20
_REPLY_LIMIT: Final = 16 * 1024
_MAX_SURFACES: Final = 64

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_SCREEN = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


class UiReply(StrictRequest):
    """What one open page reports about one request."""

    id: _Id
    surface: _Id
    done: bool
    device: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    visible: bool
    idle: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    views: Annotated[list[_View], Field(max_length=len(VIEWS))]
    file: _Text | None = None
    detached: bool = False
    shown: bool = False
    reason: Annotated[str, StringConstraints(max_length=200)] = ""

    @property
    def attended(self) -> bool:
        """Somebody used this page recently."""
        return self.visible and self.idle <= ATTENDED_SECONDS


@dataclass
class _Ask:
    replies: dict[str, UiReply] = field(default_factory=dict)
    changed: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Show:
    """The latest file the user was asked to look at."""

    event: dict[str, Any]
    at: float
    shown: dict[str, UiReply] = field(default_factory=dict)
    handled: set[str] = field(default_factory=set)

    @property
    def seen(self) -> bool:
        return any(reply.attended for reply in self.shown.values())


def _ago(seconds: float) -> str:
    if seconds < 90:
        return f"{round(seconds)} s"
    return f"{round(seconds / 60)} min" if seconds < 90 * 60 else f"{round(seconds / 3600)} h"


class UiControl:
    """Send requests to the open pages and collect their answers. Use on the serving loop."""

    def __init__(
        self, reading: ReadingService, docs_root: Path,
        select_window: Callable[[int], Awaitable[tuple[int, dict[str, Any]]]], *, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._reading = reading
        self._root = docs_root.resolve()
        self._select_window = select_window
        self._clock = clock
        self._asks: dict[str, _Ask] = {}
        self._show: _Show | None = None

    async def show(self, paths: list[str], page: int = 0, line: int = 0) -> dict[str, Any]:
        """Open files as preview tabs and bring the first one up on the user's pages."""
        if not 1 <= len(paths) <= MAX_PATHS:
            raise ValueError(f"give 1 to {MAX_PATHS} paths")
        opened, errors = [], []
        for path in paths:
            try:
                opened.append(await self._open(path))
            except ValueError as exc:
                errors.append({"path": path, "error": str(exc)})
        result: dict[str, Any] = {"ok": bool(opened) and not errors}
        if errors:
            result["errors"] = errors
        if not opened:
            return result
        first = opened[0]
        event = {"op": "show", "rel": first["rel"], "name": first["name"]}
        if page > 0:
            event["page"] = page
        if line > 0:
            event["line"] = line
        request_id = secrets.token_hex(8)
        self._show = show = _Show({"id": request_id, **event}, self._clock())
        replies, silent = await self._ask(request_id, event, SHOW_SECONDS)
        for reply in replies:
            self._note(show, reply)
        # A main page whose preview lives in its own window leaves the file to that window.
        pages = [reply for reply in replies if reply.reason != "popped"]
        result["showing"] = self._display(first["rel"])
        result["open_tabs"] = [self._display(item["rel"]) for item in opened]
        result["shown_on"] = [self._row(reply) for reply in pages if reply.shown]
        missed = [{"device": reply.device, "why": reply.reason or "did not finish loading"} for reply in pages if not reply.shown]
        if missed:
            result["not_shown_on"] = missed
        if silent:
            result["silent_pages"] = silent
        result["summary"] = self._summary(first["name"], pages, silent)
        return result

    def _summary(self, name: str, pages: list[UiReply], silent: int) -> str:
        shown = [reply for reply in pages if reply.shown]
        attended = sorted({reply.device for reply in shown if reply.attended})
        later = f"it also comes up by itself on the next page the user opens within {_ago(PENDING_SECONDS)}"
        waiting = ", ".join(sorted({reply.device for reply in pages if reply.reason == "busy"}))
        if attended:
            also = f" On {waiting} the user is busy, so it waits behind a button there." if waiting else ""
            return f"{name} is on screen on {', '.join(attended)}.{also}"
        if waiting:
            return f"The user is busy on {waiting}: {name} waits behind a button there and is not displayed yet."
        if shown:
            idle = min(reply.idle for reply in shown)
            devices = ", ".join(sorted({reply.device for reply in shown}))
            return f"{name} is displayed on {devices}, but nobody has used that page for {_ago(idle)}; {later}."
        unknown = (
            f"{silent} connected page(s) did not answer: asleep, or running an older version until the user reloads them"
            if silent else "no page is in front of the user"
        )
        return f"{name} is NOT confirmed on any screen: {unknown}. It is in the open-files list, and {later}."

    async def screen(self) -> dict[str, Any]:
        """Describe the pages that answer right now, the open tabs and what became of the last ``show``."""
        replies, silent = await self._ask(secrets.token_hex(8), {"op": "state"}, STATE_SECONDS)
        listed = await self._reading.list_open()
        result: dict[str, Any] = {
            "ok": True,
            "on_screen": [self._row(reply) for reply in sorted(replies, key=lambda r: r.idle) if reply.visible],
            "in_background": [self._row(reply) for reply in replies if not reply.visible],
            "silent_pages": silent,
            "open_tabs": [self._display(item["rel"]) for item in listed["items"]],
        }
        if self._show is not None:
            result["last_show"] = {
                "file": self._display(self._show.event["rel"]), "asked": f"{_ago(self._clock() - self._show.at)} ago",
                "shown_on": sorted({reply.device for reply in self._show.shown.values()}), "user_was_there": self._show.seen,
            }
        return result

    async def go(self, view: str = "", window: int = -1) -> dict[str, Any]:
        """Move the user's pages to another view, or the terminal to another tmux window."""
        if view and view not in VIEWS:
            raise ValueError(f"view must be one of {', '.join(VIEWS)}")
        if not view and window < 0:
            raise ValueError("give a view, a terminal window number, or both")
        result: dict[str, Any] = {"ok": True}
        if window >= 0:
            _status, answer = await self._select_window(window)
            if not answer.get("ok"):
                raise ValueError(f"terminal window {window}: {answer.get('why') or 'not available'}")
            result["window"] = window
        if view:
            replies, silent = await self._ask(secrets.token_hex(8), {"op": "go", "view": view}, STATE_SECONDS)
            moved = [reply for reply in replies if reply.visible and view in reply.views]
            result |= {"ok": bool(moved), "moved": [self._row(reply) for reply in moved], "silent_pages": silent}
            if not moved:
                result["error"] = "no page in front of the user made the change"
        return result

    async def close(self, paths: list[str]) -> dict[str, Any]:
        """Close preview tabs; the files themselves are untouched."""
        if not 1 <= len(paths) <= MAX_PATHS:
            raise ValueError(f"give 1 to {MAX_PATHS} paths")
        closed, errors = [], []
        for path in paths:
            try:
                rel, is_abs = self._key(path)
                status, body = await self._reading.change_open_list({"action": "close", "rel": rel, "abs": is_abs}, allow_abs=True)
                if status != 200:
                    raise ValueError("is not open")
                closed.append(self._display(rel))
            except ValueError as exc:
                errors.append({"path": path, "error": str(exc)})
        return {"ok": not errors, "closed": closed, **({"errors": errors} if errors else {})}

    def pending(self, surface: str) -> dict[str, Any] | None:
        """The last ``show``, for a page that has not handled it while the user may have missed it."""
        show = self._show
        if show is None or show.seen or surface in show.handled or self._clock() - show.at > PENDING_SECONDS:
            return None
        return dict(show.event)

    def reply(self, reply: UiReply) -> bool:
        """Record one page's answer; False when nothing is waiting for it."""
        known = False
        if self._show is not None and self._show.event["id"] == reply.id:
            self._note(self._show, reply)
            known = True
        ask = self._asks.get(reply.id)
        if ask is not None and (reply.surface in ask.replies or len(ask.replies) < _MAX_SURFACES):
            ask.replies[reply.surface] = reply
            ask.changed.set()
            known = True
        return known

    @staticmethod
    def _note(show: _Show, reply: UiReply) -> None:
        if not reply.done:
            return
        if reply.shown:
            show.shown[reply.surface] = reply
        if reply.shown or reply.reason not in ("hidden", "popped"):
            show.handled.add(reply.surface)

    def _display(self, rel: str) -> str:
        """The absolute path of a tab, whichever way it is keyed."""
        return str(self._root / rel.removeprefix("abs:"))

    def _row(self, reply: UiReply) -> dict[str, Any]:
        row: dict[str, Any] = {"device": reply.device, "last_touched": f"{_ago(reply.idle)} ago"}
        if reply.detached:
            row["window"] = "separate preview window"
        if reply.visible:
            row["views"] = reply.views
            if reply.file:
                row["file"] = self._display(reply.file)
        return row

    def _key(self, path: str) -> tuple[str, bool]:
        """Key a path the way the file browser does, so one file never gets two tabs."""
        target = Path(path).expanduser()
        if not target.is_absolute():
            raise ValueError("needs an absolute path")
        target = target.resolve()
        if target.is_relative_to(self._root):
            return target.relative_to(self._root).as_posix(), False
        return str(target), True

    async def _open(self, path: str) -> dict[str, Any]:
        rel, is_abs = self._key(path)
        status, body = await self._reading.change_open_list({"action": "open", "rel": rel, "abs": is_abs}, allow_abs=True)
        if status == 200:
            return body["item"]
        if body.get("error") == "too_many_open":
            raise ValueError("too many files are open in the preview; close some first")
        raise ValueError("is not an existing file")

    async def _ask(self, request_id: str, event: dict[str, Any], limit: float) -> tuple[list[UiReply], int]:
        """Publish one request; return the answers and how many connected pages stayed silent."""
        ask = self._asks[request_id] = _Ask()
        expected = self._reading.watch.subscriber_count
        started = asyncio.get_running_loop().time()
        try:
            self._reading.watch.publish("ui", {"kind": "ui", "id": request_id, **event})
            while True:
                left = started + limit - asyncio.get_running_loop().time()
                if all(reply.done for reply in ask.replies.values()):
                    if len(ask.replies) >= expected:
                        break
                    left = min(left, started + ACK_SECONDS - asyncio.get_running_loop().time())
                if left <= 0:
                    break
                ask.changed.clear()
                try:
                    await asyncio.wait_for(ask.changed.wait(), left)
                except TimeoutError:
                    continue
        finally:
            del self._asks[request_id]
        return list(ask.replies.values()), max(0, expected - len(ask.replies))


def create_webui_mcp_server(control: UiControl) -> MCPServer:
    """Create the ``webui`` tools over one :class:`UiControl`."""
    server = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)

    async def _explained(work: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        # The SDK hides exception text from the model, so refusals are answered as data.
        try:
            return await work
        except (ValueError, OSError, TimeoutError) as exc:
            return {"ok": False, "error": str(exc) or type(exc).__name__}

    async def show(paths: list[str], page: int = 0, line: int = 0) -> dict[str, Any]:
        """Put files in front of the user, in the preview of the browser page they have open.

        `paths` are absolute paths on this Mac: images, PDFs, Markdown, notebooks, Office files, source code. The first one
        is brought up; the others become tabs next to it. `page` (PDF) or `line` (text) says where to open the first one.
        Call it again after changing a file to reload it. `summary` says what the user can see; repeat that, not a guess.
        """
        return await _explained(control.show(paths, page, line))

    async def screen() -> dict[str, Any]:
        """Tell which devices have the WebUI open right now, what each one displays, and which preview tabs exist.

        `last_touched` shows which device the user is really using. `silent_pages` are connected but asleep or outdated.
        """
        return await _explained(control.screen())

    async def go(view: str = "", window: int = -1) -> dict[str, Any]:
        """Switch the user's page to `view` (terminal, files, preview or explainer), or the terminal to tmux window `window`.

        This moves what the user is looking at, so use it only when they ask. `show` already brings the preview up.
        """
        return await _explained(control.go(view, window))

    async def close(paths: list[str]) -> dict[str, Any]:
        """Close preview tabs by absolute path. The files are not touched. Leave tabs the user opened alone unless asked."""
        return await _explained(control.close(paths))

    for tool, annotations in ((show, _SCREEN), (screen, _READ), (go, _SCREEN), (close, _SCREEN)):
        # `show` has to be visible without a tool search, or a session falls back to `open` on the Mac.
        server.add_tool(tool, annotations=annotations, meta={"anthropic/alwaysLoad": True} if tool is show else None)
    return server


async def _get_pending(h: BaseHandler) -> dict[str, Any]:
    return {"show": h.settings["workspace_ui"].pending(h.get_query_argument("surface", ""))}


async def _post_reply(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    try:
        reply = UiReply.model_validate(h._json())
    except ValidationError:
        return 400, {"ok": False, "error": "bad_request"}
    return 200, {"ok": h.settings["workspace_ui"].reply(reply)}


_PendingHandler = json_route(BaseHandler, get=_get_pending, name="_PendingHandler")
_ReplyHandler = json_route(BaseHandler, post=_post_reply, body_limit=_REPLY_LIMIT, name="_ReplyHandler")


def ui_control_routes(control: UiControl) -> list[tuple]:
    """Return the page routes and the MCP endpoint mounted by create_workspace_app."""
    return [
        (r"/api/ui/pending/?", _PendingHandler),
        (r"/api/ui/reply/?", _ReplyHandler),
        (r"/mcp/webui/?", mcp_http_handler(BaseHandler, create_webui_mcp_server(control))),
    ]
