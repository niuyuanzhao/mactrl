"""Shared reply type, request parsing and the generic Tornado route adapter."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import json
from typing import Any

from tornado import web

from mpcore.catalog import MessageCatalog

MSG = MessageCatalog("mpworkspace.control_panel")
"""Legacy user-visible reply strings (``control_panel/messages.json``); ``MSG.message(key, **fields)``."""


@dataclass(frozen=True)
class PanelReply:
    """HTTP status, JSON body and extra response headers produced by one control-panel operation."""

    status: int
    body: dict[str, Any]
    headers: Mapping[str, str] = field(default_factory=dict)


def ok(body: dict[str, Any], **headers: str) -> PanelReply:
    """Return a 200 reply with the given JSON body."""
    return PanelReply(200, body, headers)


def fail(status: int, error: str, detail: str | None = None, **extra: Any) -> PanelReply:
    """Return an error reply in the legacy `{error, detail?}` shape."""
    body: dict[str, Any] = {"error": error}
    if detail is not None:
        body["detail"] = detail
    body.update(extra)
    return PanelReply(status, body)


def bad_request(detail: str, **extra: Any) -> PanelReply:
    """Return the legacy 400 `{error: bad_request, detail}` reply."""
    return fail(400, "bad_request", detail, **extra)


def parse_json_object(body: bytes) -> dict[str, Any] | None:
    """Decode a request body into a JSON object; an empty body is `{}`, anything else invalid is None."""
    value, _ = _decode_json_object(body)
    return value


def _decode_json_object(body: bytes) -> tuple[dict[str, Any] | None, Exception | str | None]:
    if not body:
        return {}, None
    try:
        value = json.loads(body)
    except (ValueError, RecursionError) as exc:
        return None, exc
    if not isinstance(value, dict):
        return None, "not_object"
    return value, None


def query_dict(handler: web.RequestHandler) -> dict[str, list[str]]:
    """Return the request query arguments decoded as UTF-8 strings (undecodable values are dropped)."""
    out: dict[str, list[str]] = {}
    for key, values in handler.request.query_arguments.items():
        decoded: list[str] = []
        for raw in values:
            try:
                decoded.append(raw.decode("utf-8"))
            except UnicodeDecodeError:
                decoded.append("\x00")
        out[key] = decoded
    return out


def make_handler(
    base_handler: type[web.RequestHandler],
    *,
    get: Callable[[dict[str, list[str]]], Awaitable[PanelReply]] | None = None,
    post: Callable[[dict[str, Any]], Awaitable[PanelReply]] | None = None,
    invalid_json: PanelReply | Callable[[Exception], PanelReply] | None = None,
    not_object: PanelReply | None = None,
) -> type[web.RequestHandler]:
    """Build an authenticated handler class mapping GET(query) and POST(json object) onto async operations."""
    default_bad = bad_request("invalid json")
    get_op, post_op = get, post

    def reject(cause: Exception | str | None) -> PanelReply:
        if cause == "not_object" and not_object is not None:
            return not_object
        if callable(invalid_json):
            return invalid_json(cause if isinstance(cause, Exception) else ValueError("expected JSON object"))
        if invalid_json is not None:
            return invalid_json
        return default_bad

    class _PanelHandler(base_handler):  # type: ignore[misc, valid-type]
        def _send(self, reply: PanelReply) -> None:
            self.set_status(reply.status)
            self.set_header("Cache-Control", "no-store")
            for key, value in reply.headers.items():
                self.set_header(key, value)
            self.finish(reply.body)

        async def _handle_get(self) -> None:
            if get_op is None:
                raise web.HTTPError(405)
            self._send(await get_op(query_dict(self)))

        async def _handle_post(self) -> None:
            if post_op is None:
                raise web.HTTPError(405)
            payload, cause = _decode_json_object(bytes(self._body))
            if payload is None:
                self._send(reject(cause))
                return
            self._send(await post_op(payload))

    methods: dict[str, Any] = {}
    if get_op is not None:
        methods["get"] = _PanelHandler._handle_get
    if post_op is not None:
        methods["post"] = _PanelHandler._handle_post
    return type("PanelRouteHandler", (_PanelHandler,), methods)
