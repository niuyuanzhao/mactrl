"""Shared Tornado request handler base: ingress gate, authentication, and bounded bodies."""

from __future__ import annotations

import json
import math
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict
from tornado import iostream, web

from mpcore.http_guard import check_fetch_metadata, check_safe_next_url, check_ws_origin
from mpcore.watch import SseEvent, SseFramer
from mpworkspace.ui_text import ui_text

WORK_TIMEOUT = 15
BODY_LIMIT = 16 * 1024**2


class StrictRequest(BaseModel):
    """Base for strict JSON request bodies: no extra keys, no type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True)


@web.stream_request_body
class BaseHandler(web.RequestHandler):
    """Gate requests at the headers, before parsing or receiving their bodies.

    Order: Fetch Metadata gate, protocol transport gate, identity (serve entrance,
    loopback bypass, signed cookie, Basic credentials), then body admission.
    """

    _navigation = False
    _public = False
    _body_limit = BODY_LIMIT
    # Quick-create endpoints (legacy _QuickCreateHandler) answer errors as {ok: false, why}.
    _json_errors = False

    def set_default_headers(self) -> None:
        self.set_header("Cache-Control", "no-store")
        self.set_header("X-Content-Type-Options", "nosniff")

    async def prepare(self) -> None:
        if not await self._admit():
            return
        self._prepare_body_buffer()

    def _is_navigation_request(self) -> bool:
        if self.request.method not in {"GET", "HEAD"}:
            return False
        mode = self.request.headers.get("Sec-Fetch-Mode")
        if mode:
            return mode == "navigate"
        accept = self.request.headers.get("Accept")
        if accept is None:
            return self._navigation
        return "text/html" in accept

    def _check_ingress(self) -> None:
        """Apply the Fetch Metadata / Origin gate.

        Non-browser clients (no Origin, no Sec-Fetch-*) pass. A browser that sends an allowlisted
        Origin but no Sec-Fetch-Site (older Safari) passes too, as in the legacy gate; a foreign or
        opaque Origin without Sec-Fetch-Site is refused.
        """
        headers = self.request.headers
        if not headers.get("Sec-Fetch-Site") and headers.get("Origin") is not None:
            try:
                allowed = check_ws_origin(headers, self.settings["workspace_ingress"].allowed_origins).allowed
            except ValueError:
                allowed = False
            if not allowed:
                raise web.HTTPError(403)
            return
        try:
            decision = check_fetch_metadata(
                self.request.method,
                self.request.headers,
                is_navigation=self._navigation,
                allow_missing_non_browser=True,
                policy=self.settings["workspace_ingress"],
            )
        except ValueError:
            raise web.HTTPError(403) from None
        if not decision.allowed:
            raise web.HTTPError(decision.status_code)

    async def _admit(self) -> bool:
        """Run the ingress, transport, and identity gates; False once a response was finished."""
        self._check_ingress()
        self._check_transport()
        if self._public:
            return True
        auth = self.settings["workspace_auth"]
        identity = auth.identify(self)
        if not identity:
            password = auth.basic_password(self)
            if password is not None:
                if await self._run(auth.verify_password, password):
                    auth.set_session_cookie(self)
                    identity = b"ok"
                else:
                    await auth.delay_failure()
        if identity:
            self.current_user = identity
            return True
        if self._is_navigation_request():
            target = check_safe_next_url(self.request.uri)
            self.redirect("/login?" + urlencode({"next": target}))
            return False
        raise web.HTTPError(401)

    def get_current_user(self):
        auth = self.settings.get("workspace_auth")
        return auth.identify(self) if auth is not None else None

    def _prepare_body_buffer(self) -> None:
        self._body = bytearray()
        if self.request.connection is not None:
            # Leave headroom above _body_limit so data_received emits JSON 413 on chunked overflow.
            self.request.connection.set_max_body_size(self._body_limit + 1024 * 1024)
        length = self.request.headers.get("Content-Length")
        if length is not None:
            try:
                if int(length) > self._body_limit:
                    raise web.HTTPError(413)
            except ValueError:
                raise web.HTTPError(400) from None

    def _check_transport(self) -> None:
        """Apply any protocol-specific headers gate before authentication."""

    def data_received(self, chunk: bytes) -> None:
        if self._finished:
            return
        body = getattr(self, "_body", None)
        if body is None:
            return
        if len(body) + len(chunk) > self._body_limit:
            self.send_error(413)
        else:
            body.extend(chunk)

    def write_error(self, status_code: int, **kwargs) -> None:
        """Legacy error bodies: ``"<code>\n"`` as text; 401 carries the Basic challenge."""
        if status_code == 401:
            self.set_header("WWW-Authenticate", 'Basic realm="Workspace"')
        if self._json_errors:
            why = {401: "auth", 403: "cross_site", 405: "method_not_allowed"}.get(status_code, "request_failed")
            self.finish({"ok": False, "why": why})
            return
        self.set_header("Content-Type", "text/plain; charset=UTF-8")
        self.finish(ui_text("auth.required") if status_code == 401 else f"{status_code}\n")

    def _json(self):
        try:
            return json.loads(bytes(getattr(self, "_body", b"")))
        except (ValueError, RecursionError):
            raise web.HTTPError(400) from None

    def _query_path(self, default: str | None = None) -> str:
        path = self.get_query_argument("rel", None, strip=False)
        if path is None:
            path = self.get_query_argument("path", default, strip=False)
        if path is None:
            raise web.MissingArgumentError("rel")
        return path

    async def _stream_watch(self, subscription) -> None:
        self._subscription = subscription
        self.set_header("Content-Type", "text/event-stream; charset=UTF-8")
        self.set_header("X-Accel-Buffering", "no")
        try:
            frame = SseFramer.encode_comment("connected")
            while True:
                self.write(frame)
                await self.flush()
                try:
                    event = await subscription.get(timeout=15)
                except TimeoutError:
                    frame = SseFramer.encode_comment()
                else:
                    frame = SseFramer.encode(
                        SseEvent(id=str(event.seq), event=event.event, data=json.dumps(event.data))
                    )
        except (StopAsyncIteration, iostream.StreamClosedError):
            return
        finally:
            subscription.close()
            self._subscription = None

    async def _run(self, operation, *args, timeout: float = WORK_TIMEOUT):
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise web.HTTPError(400)
        bounded_timeout = min(float(timeout), 125.0)
        try:
            return await self.settings["workspace_pool"].submit(operation, *args, timeout=bounded_timeout)
        except TimeoutError:
            raise web.HTTPError(504) from None
        except (ValueError, TypeError, NotADirectoryError, IsADirectoryError):
            raise web.HTTPError(400) from None
        except FileExistsError:
            raise web.HTTPError(409) from None
        except FileNotFoundError:
            raise web.HTTPError(404) from None
        except PermissionError:
            raise web.HTTPError(403) from None
