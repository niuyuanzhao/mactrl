"""Ingress Unicode repair of lone UTF-16 surrogate escapes in JSON request bodies."""

from __future__ import annotations

import re
from collections import deque

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


_SURROGATE_HINT = re.compile(rb"\\u[dD][89a-fA-F]")
# Consume literal backslashes and valid pairs before considering lone escapes.
_SURROGATE_ESCAPE = re.compile(
    rb"\\\\|\\u[dD][89a-bA-B][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    rb"|(\\u[dD][89a-fA-F][0-9a-fA-F]{2})"
)


def sanitize_lone_surrogates(raw: bytes) -> bytes:
    """Replace only unpaired surrogate escapes, without changing byte offsets."""
    if _SURROGATE_HINT.search(raw) is None:
        return raw
    repaired = None
    for match in _SURROGATE_ESCAPE.finditer(raw):
        if match.group(1) is not None:
            if repaired is None:
                repaired = bytearray(raw)
            repaired[match.start():match.end()] = b"\\ufffd"
    return raw if repaired is None else bytes(repaired)


class _BodyRejected(HTTPException):
    pass


class LoneSurrogateMiddleware:
    """Repair complete UTF-8 JSON POSTs; bound body reads and preserve disconnects."""

    def __init__(self, app: ASGIApp, max_body_bytes: int = 32 * 1024 * 1024) -> None:
        if type(max_body_bytes) is not int or max_body_bytes < 0:
            raise ValueError("max_body_bytes must be a nonnegative integer.")
        self._app = app
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self._app(scope, receive, send)
            return

        content_type = Headers(raw=scope.get("headers", [])).get("content-type", "")
        is_json = not content_type or "json" in content_type.lower()
        pending: deque[Message] = deque()
        total = 0
        body_complete = False

        async def bounded_receive() -> Message:
            nonlocal total, body_complete
            message = await receive()
            if message["type"] == "http.request" and not body_complete:
                total += len(message.get("body", b""))
                if total > self._max_body_bytes:
                    raise _BodyRejected(413, "Request body too large.")
                body_complete = not message.get("more_body", False)
            return message

        async def replay() -> Message:
            if pending:
                return pending.popleft()
            if not is_json or body_complete:
                return await bounded_receive()
            buffered = bytearray()
            saw_chunk = False
            while True:
                message = await bounded_receive()
                if message["type"] != "http.request":
                    if saw_chunk:
                        pending.append(message)
                        return {"type": "http.request", "body": bytes(buffered), "more_body": True}
                    return message
                saw_chunk = True
                buffered.extend(message.get("body", b""))
                if body_complete:
                    break
            raw = bytes(buffered)
            try:
                raw.decode("utf-8")
                if b"\x00" in raw:
                    raise ValueError("NUL in JSON body")
            except ValueError:
                raise _BodyRejected(400, "Expected a UTF-8 JSON body.") from None
            return {"type": "http.request", "body": sanitize_lone_surrogates(raw), "more_body": False}

        try:
            await self._app(scope, replay, send)
        except _BodyRejected as exc:
            await PlainTextResponse(exc.detail, status_code=exc.status_code)(scope, receive, send)
