"""Multiplexed reading-sync wire protocol accepted on ``POST /api/read``.

One JSON body carries exactly one action, checked in this order:

- ``{"open"|"peek": {rel, name?, abs?, no_ptr?}}`` -> ``{pos, t, doc, ver, meta}``; ``open`` also
  records the last-opened file unless ``no_ptr`` is true (inside the object or at the top level).
- ``{"save": {rel, pos, base?, doc?, ver?, abs?}}`` -> ``{ok, t, doc}`` or, when the base is stale or
  the source changed, ``{ok, stale, t, pos, doc[, version_mismatch, ver]}`` carrying the winner.
- ``{"trace": text}`` -> ``{ok}`` after logging one line.
- ``{"close": true, "if_rel"?: rel}`` -> ``{ok}``; clears only the last-opened pointer.
- ``{"last": true}`` -> ``{rel, name, pos, t, doc}`` or ``{"rel": null}``.

Malformed requests answer 400 ``{"error": "bad_request", "detail": ...}``. Absolute paths
(``abs:/...`` or ``abs: true``) are honoured only for same-page requests (``Sec-Fetch-Site`` of
``same-origin``, ``none`` or absent); the handler's ingress gate has already refused cross-site
callers before the body is read.
"""

from __future__ import annotations

from functools import partial
import json
import sys
from typing import Any

from mpworkspace.reading import POSITION_LIMIT_BYTES, ReadingService

_ACTIONS = ("open", "peek", "save", "trace", "close", "last")
_SAME_PAGE_SITES = (None, "same-origin", "none")
_TRACE_LIMIT = 300


def same_page_request(headers: Any) -> bool:
    """Return True when the request came from the workspace page itself (Sec-Fetch-Site absent,
    ``same-origin`` or ``none``), the condition for honouring absolute preview paths."""
    return headers.get("Sec-Fetch-Site") in _SAME_PAGE_SITES


def legacy_read_body(payload: Any) -> bool:
    """Return True when a parsed /api/read body uses the multiplexed action keys."""
    return isinstance(payload, dict) and any(key in payload for key in _ACTIONS)


def _bad_request(detail: str) -> tuple[int, dict[str, Any]]:
    return 400, {"error": "bad_request", "detail": detail}


def _given(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


async def handle_legacy_read(handler: Any, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Dispatch one multiplexed reading action and return (HTTP status, JSON body).

    ``handler`` supplies ``settings["workspace_reading"]`` and ``request.headers``. When the file
    service is mounted, open/peek also bypass its stat cache for the resolved source. Invalid paths
    and shapes map to 400; storage and worker failures propagate to the caller's error envelope.
    """
    reading: ReadingService = handler.settings["workspace_reading"]
    allow_abs = same_page_request(handler.request.headers)
    action = next((key for key in ("open", "peek") if isinstance(payload.get(key), dict)), None)
    if action is not None:
        target = payload[action]
        rel, name = target.get("rel"), target.get("name")
        if not isinstance(rel, str) or not rel:
            return _bad_request("rel")
        set_pointer = action == "open" and target.get("no_ptr") is not True and payload.get("no_ptr") is not True
        abs_flag = target.get("abs") is True
        files = handler.settings.get("workspace_files")
        path = None
        try:
            if files is not None:
                path, canonical_rel, abs_flag = await handler.settings["workspace_pool"].submit(
                    partial(reading._resolve, rel, abs_flag=abs_flag, allow_abs=allow_abs), timeout=15,
                )
                # Pin the read to this alias target. The relative prefix keeps `abs:` filenames literal.
                rel = canonical_rel if abs_flag else f"./{canonical_rel}"
            result = await reading.open_document(
                rel, name=_given(name), abs_flag=abs_flag, allow_abs=allow_abs, set_pointer=set_pointer,
            )
        except ValueError:
            return _bad_request("rel")
        if files is not None and path is not None:
            files.bypass_stat_cache(path)
        return 200, result

    if isinstance(payload.get("save"), dict):
        save = payload["save"]
        rel, pos = save.get("rel"), save.get("pos")
        if not isinstance(rel, str) or not rel:
            return _bad_request("rel")
        if not isinstance(pos, dict):
            return _bad_request("pos")
        try:
            # Measured as the wire protocol always has: default separators, non-ASCII kept.
            size = len(json.dumps(pos, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        except (TypeError, ValueError, RecursionError):
            return _bad_request("pos")
        if size > POSITION_LIMIT_BYTES:
            return _bad_request("too_big")
        base = save.get("base")
        try:
            result = await reading.save_document(
                rel,
                pos,
                base=base if type(base) is int else None,
                doc=_given(save.get("doc")),
                ver=_given(save.get("ver")),
                abs_flag=save.get("abs") is True,
                allow_abs=allow_abs,
            )
        except ValueError:
            return _bad_request("rel")
        return 200, result

    if isinstance(payload.get("trace"), str):
        sys.stderr.write(f"[workspace] readtrace {repr(payload['trace'][:_TRACE_LIMIT])[1:-1]}\n")
        return 200, {"ok": True}

    if payload.get("close") is True:
        if_rel = payload.get("if_rel")
        if "if_rel" in payload and (not isinstance(if_rel, str) or not if_rel):
            return _bad_request("if_rel")
        try:
            await reading.clear_pointer(if_rel, allow_abs=allow_abs)
        except ValueError:
            return _bad_request("if_rel")
        return 200, {"ok": True}

    if payload.get("last") is True:
        return 200, await reading.last_document(allow_abs=allow_abs)

    return _bad_request("need open|save|close|last")
