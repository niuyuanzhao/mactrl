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
from tornado import iostream, web

from mpcore.watch import SseEvent, SseFramer, WatchEvent
from mpworkspace.handler_base import BaseHandler, StrictRequest
from mpworkspace.reading_routes import handle_legacy_read, legacy_read_body, same_page_request

_STAT_LIMIT = 64
_NEED_ACTION = "need open|save|close|last"


class _ProgressRequest(StrictRequest):
    doc_key: str
    pos: dict
    base: StrictInt | None = None
    ver: str | None = None


def _body_json(handler: BaseHandler) -> Any:
    """Decode the buffered request body, or return None when it is not JSON."""
    try:
        return json.loads(bytes(getattr(handler, "_body", b"")))
    except (ValueError, RecursionError):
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


class _StatHandler(BaseHandler):
    async def _probe(self, items: list[dict[str, Any]]) -> None:
        if not items:
            self.write({"ok": True, "at": time.time_ns() // 1_000_000, "states": {}})
            return
        batch = await self.settings["workspace_files"].stat_batch(
            items, allow_abs=same_page_request(self.request.headers),
        )
        self.write({"ok": True, **batch})

    def _refuse(self) -> None:
        self.set_status(400)
        self.write({"ok": False, "error": "bad_request", "detail": "items"})

    async def get(self) -> None:
        query = self.get_query_argument("items", None)
        if query is None:
            listed = await self.settings["workspace_reading"].list_open()
            await self._probe([{"id": item["id"], "rel": item["rel"], "abs": item["abs"]} for item in listed["items"]])
            return
        try:
            items = _stat_items(json.loads(query))
        except (ValueError, RecursionError):
            items = None
        if items is None:
            self._refuse()
            return
        await self._probe(items)

    async def post(self) -> None:
        payload = _body_json(self)
        items = _stat_items(payload.get("items") if isinstance(payload, dict) else None)
        if items is None:
            self._refuse()
            return
        await self._probe(items)


class _OpenHandler(BaseHandler):
    async def get(self) -> None:
        self.write(await self.settings["workspace_reading"].list_open())

    async def post(self) -> None:
        payload = _body_json(self)
        if not isinstance(payload, dict):
            self.set_status(400)
            self.write({"ok": False, "error": "bad_request"})
            return
        status, body = await self.settings["workspace_reading"].change_open_list(
            payload, allow_abs=same_page_request(self.request.headers),
        )
        self.set_status(status)
        self.write(body)


class _ProgressHandler(BaseHandler):
    async def get(self) -> None:
        try:
            result = await self.settings["workspace_reading"].get_progress(self.get_query_argument("doc_key"))
        except ValueError:
            raise web.HTTPError(400) from None
        if result is None:
            self.set_header("Content-Type", "application/json; charset=UTF-8")
            self.write("null")
        else:
            self.write(result)

    async def post(self) -> None:
        payload = _body_json(self)
        if not isinstance(payload, dict):
            self.set_status(400)
            self.write({"error": "bad_request"})
            return
        if legacy_read_body(payload):
            status, body = await handle_legacy_read(self, payload)
            self.set_status(status)
            self.write(body)
            return
        try:
            request = _ProgressRequest.model_validate(payload)
            result = await self.settings["workspace_reading"].save_progress(**request.model_dump())
        except (ValidationError, ValueError):
            self.set_status(400)
            self.write({"error": "bad_request", "detail": _NEED_ACTION})
            return
        self.write(result)


class _WatchHandler(BaseHandler):
    _subscription = None
    _keepalive_seconds = 25.0

    async def get(self) -> None:
        raw_id = self.request.headers.get("Last-Event-ID")
        cursor = raw_id if raw_id is not None else self.get_query_argument("after", None)
        try:
            after = int(cursor) if cursor is not None else None
        except ValueError:
            raise web.HTTPError(400) from None
        try:
            subscription = self.settings["workspace_reading"].subscribe_watch(after_seq=after)
        except RuntimeError:
            raise web.HTTPError(503) from None
        self._subscription = subscription
        self.set_header("Content-Type", "text/event-stream")
        self.set_header("X-Accel-Buffering", "no")
        try:
            await self.flush()
            while True:
                try:
                    event = await subscription.get(timeout=self._keepalive_seconds)
                except TimeoutError:
                    self.write(SseFramer.encode_comment())
                else:
                    self.write(_legacy_frame(event))
                await self.flush()
        except (StopAsyncIteration, iostream.StreamClosedError):
            return
        finally:
            subscription.close()
            self._subscription = None

    def on_connection_close(self) -> None:
        if self._subscription is not None:
            self._subscription.close()
        super().on_connection_close()


def reading_http_routes() -> list[tuple]:
    """Return the reading-sync routes mounted by create_workspace_app."""
    return [
        (r"/api/preview/stat/?", _StatHandler),
        (r"/api/preview/open/?", _OpenHandler),
        (r"/api/read/?", _ProgressHandler),
        (r"/api/read/watch/?", _WatchHandler),
    ]
