"""Reading-sync HTTP routes: preview stat probes, the open-tab list, positions, and the watch stream.

Wire contract (the legacy page protocol):

- ``GET /api/preview/stat`` probes every open tab (or the JSON ``items`` query); ``POST`` takes
  ``{"items": [{id, rel, abs?}, ...]}`` (1-64). Both answer ``{ok: true, at, states: {id: {status,
  ver, meta}}}``; malformed items answer 400 ``{ok: false, error: "bad_request", detail: "items"}``.
- ``GET /api/preview/open`` returns the shared list; ``POST`` applies ``{action: "open"|"close", ...}``
  and answers with the status chosen by ``ReadingService.change_open_list``.
- ``GET /api/read/watch`` streams unnamed SSE ``data:`` frames (``id:`` carries ``seq``), dispatched
  by browsers through ``EventSource.onmessage`` on the payload ``kind``: position events
  ``{kind: "pos", rel, t, doc, pos, seq}``, ``{kind: "open_list", rev, action, id, items, seq}`` and
  ``{kind: "resync", seq}``. An idle stream carries a ``: ping`` comment every 25 seconds.

Absolute paths are honoured only for same-page requests; the ingress gate has already refused
cross-site callers before any body is read.
"""

from __future__ import annotations

import json
import time
from typing import Any

from pydantic import StrictInt, ValidationError
from tornado import web

from mpcore.watch import SseEvent, SseFramer, WatchEvent
from mpworkspace.handler_base import BaseHandler, StrictRequest, json_route, parse_sse_cursor
from mpworkspace.reading_routes import handle_legacy_read, legacy_read_body, same_page_request

_STAT_LIMIT = 64
_NEED_ACTION = "need open|save|close|last"


class _ProgressRequest(StrictRequest):
    doc_key: str
    pos: dict
    base: StrictInt | None = None
    ver: str | None = None


def _body_json(handler: BaseHandler) -> Any:
    try:
        return handler._json()
    except web.HTTPError:
        return None


def _stat_items(value: Any) -> list[dict[str, Any]] | None:
    """Validate 1-64 ``{id, rel, abs?}`` probe items, or return None when malformed."""
    if not isinstance(value, list) or not 1 <= len(value) <= _STAT_LIMIT:
        return None
    items = []
    for item in value:
        if not isinstance(item, dict):
            return None
        item_id, rel = item.get("id"), item.get("rel")
        if not isinstance(item_id, str) or not item_id or not isinstance(rel, str) or not rel:
            return None
        items.append({"id": item_id, "rel": rel, "abs": bool(item.get("abs"))})
    return items


def _legacy_frame(event: WatchEvent) -> bytes:
    """Encode one hub event as an unnamed SSE frame whose payload carries ``seq``."""
    payload = {"kind": "resync", "seq": event.seq} if event.event == "resync" else {**event.data, "seq": event.seq}
    return SseFramer.encode(SseEvent(id=str(event.seq), data=json.dumps(payload, ensure_ascii=False)))


async def _probe_stat(h: BaseHandler, items: list[dict[str, Any]]) -> dict[str, Any]:
    if not items:
        return {"ok": True, "at": time.time_ns() // 1_000_000, "states": {}}
    batch = await h.settings["workspace_files"].stat_batch(
        items, allow_abs=same_page_request(h.request.headers),
    )
    return {"ok": True, **batch}


async def _get_stat(h: BaseHandler) -> Any:
    query = h.get_query_argument("items", None)
    if query is None:
        listed = await h.settings["workspace_reading"].list_open()
        return await _probe_stat(h, [{"id": i["id"], "rel": i["rel"], "abs": i["abs"]} for i in listed["items"]])
    try:
        items = _stat_items(json.loads(query))
    except (ValueError, RecursionError):
        items = None
    return (400, {"ok": False, "error": "bad_request", "detail": "items"}) if items is None else await _probe_stat(h, items)


async def _post_stat(h: BaseHandler) -> Any:
    payload = _body_json(h)
    items = _stat_items(payload.get("items") if isinstance(payload, dict) else None)
    return (400, {"ok": False, "error": "bad_request", "detail": "items"}) if items is None else await _probe_stat(h, items)


_StatHandler = json_route(BaseHandler, get=_get_stat, post=_post_stat, name="_StatHandler")


async def _get_open(h: BaseHandler) -> dict[str, Any]:
    return await h.settings["workspace_reading"].list_open()


async def _post_open(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    payload = _body_json(h)
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "bad_request"}
    return await h.settings["workspace_reading"].change_open_list(
        payload, allow_abs=same_page_request(h.request.headers),
    )


async def _get_progress(h: BaseHandler) -> Any:
    try:
        result = await h.settings["workspace_reading"].get_progress(h.get_query_argument("doc_key"))
    except ValueError:
        raise web.HTTPError(400) from None
    return (200, None) if result is None else result


async def _post_progress(h: BaseHandler) -> Any:
    payload = _body_json(h)
    if not isinstance(payload, dict):
        return 400, {"error": "bad_request"}
    if legacy_read_body(payload):
        return await handle_legacy_read(h, payload)
    try:
        request = _ProgressRequest.model_validate(payload)
        return await h.settings["workspace_reading"].save_progress(**request.model_dump())
    except (ValidationError, ValueError):
        return 400, {"error": "bad_request", "detail": _NEED_ACTION}


_OpenHandler = json_route(BaseHandler, get=_get_open, post=_post_open, name="_OpenHandler")
_ProgressHandler = json_route(BaseHandler, get=_get_progress, post=_post_progress, name="_ProgressHandler")


async def _get_watch(h: BaseHandler) -> None:
    after = parse_sse_cursor(h)
    try:
        subscription = h.settings["workspace_reading"].subscribe_watch(after_seq=after)
    except RuntimeError:
        raise web.HTTPError(503) from None
    await h._stream_watch(
        subscription,
        heartbeat=h._keepalive_seconds,
        content_type="text/event-stream",
        initial_frame=None,
        encode_event=_legacy_frame,
    )


_WatchHandler = json_route(BaseHandler, get=_get_watch, name="_WatchHandler")
_WatchHandler._keepalive_seconds = 25.0  # type: ignore[attr-defined]


def reading_http_routes() -> list[tuple]:
    """Return the reading-sync routes mounted by create_workspace_app."""
    return [
        (r"/api/preview/stat/?", _StatHandler),
        (r"/api/preview/open/?", _OpenHandler),
        (r"/api/read/?", _ProgressHandler),
        (r"/api/read/watch/?", _WatchHandler),
    ]
