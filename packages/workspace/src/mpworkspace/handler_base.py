"""Shared Tornado request handler base: ingress gate, authentication, and bounded bodies."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from inspect import isawaitable
import json
import math
from typing import Any, Literal, TypeVar
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, ValidationError
from tornado import iostream, web

from mpcore.http_guard import IngressPolicy, check_fetch_metadata, check_safe_next_url, check_ws_origin
from mpcore.watch import SseEvent, SseFramer
from mpworkspace.ui_text import ui_text

WORK_TIMEOUT = 15
BODY_LIMIT = 16 * 1024**2
_ModelT = TypeVar("_ModelT", bound=BaseModel)


class StrictRequest(BaseModel):
    """Base for strict JSON request bodies: no extra keys, no type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True)


def check_browser_ingress(
    method: str, headers: Mapping[str, str], *, is_navigation: bool, policy: IngressPolicy,
) -> tuple[bool, int, str]:
    """Enforce Fetch Metadata or older allowlisted-Origin admission, returning ``(allowed, status, reason)``."""
    try:
        if not headers.get("Sec-Fetch-Site") and headers.get("Origin") is not None:
            decision = check_ws_origin(headers, policy.allowed_origins)
        else:
            decision = check_fetch_metadata(
                method, headers, is_navigation=is_navigation, allow_missing_non_browser=True, policy=policy,
            )
    except ValueError:
        return False, 403, "invalid_origin"
    return decision.allowed, decision.status_code, decision.reason


def is_navigation_request(request: Any, *, default: bool = False) -> bool:
    """Classify GET/HEAD requests as document navigations via Sec-Fetch-Mode or Accept."""
    if request.method not in ("GET", "HEAD"):
        return False
    mode = request.headers.get("Sec-Fetch-Mode")
    if mode:
        return mode == "navigate"
    accept = request.headers.get("Accept")
    return default if accept is None else "text/html" in accept


async def identify_with_basic(
    handler: web.RequestHandler, auth: Any, verify_async: Callable[[Callable[[str], bool], str], Awaitable[bool]],
) -> bytes | None:
    """Resolve session identity first, then fall back to HTTP Basic credentials with failure delay."""
    identity = (getattr(auth, "identify", None) or getattr(auth, "authenticate"))(handler)
    if identity:
        return identity if isinstance(identity, bytes) else b"ok"
    basic = getattr(auth, "basic_password", None)
    password = basic(handler) if callable(basic) else None
    if password is None:
        return None
    paced = getattr(auth, "verify_password_paced", None)
    if callable(paced):
        if await paced(password):
            auth.set_session_cookie(handler)
            return b"ok"
        return None
    if await verify_async(auth.verify_password, password):
        auth.set_session_cookie(handler)
        return b"ok"
    await auth.delay_failure()
    return None


def prepare_bounded_body(request: Any, limit: int) -> bytearray:
    """Validate Content-Length against ``limit`` and configure connection headroom for chunked 413."""
    if request.connection is not None:
        request.connection.set_max_body_size(limit + 1024 * 1024)
    length = request.headers.get("Content-Length")
    if length is not None:
        digits = length.strip()
        if not digits.isdigit():
            raise web.HTTPError(400)
        if int(digits) > limit:
            raise web.HTTPError(413)
    return bytearray()


def check_ws_origin_allowed(headers: Mapping[str, str], allowed_origins: frozenset[str] | set[str]) -> bool:
    """Return True when the WebSocket headers carry an allowlisted, non-opaque Origin."""
    try:
        return check_ws_origin(headers, allowed_origins).allowed
    except ValueError:
        return False


def parse_sse_cursor(handler: web.RequestHandler, *, reject_negative: bool = False) -> int | None:
    """Parse ``Last-Event-ID`` (precedence) or ``?after=`` integer cursor, raising HTTP 400 on bad input."""
    raw_id = handler.request.headers.get("Last-Event-ID")
    cursor = raw_id if raw_id is not None else handler.get_query_argument("after", None)
    if cursor is None:
        return None
    try:
        value = int(cursor)
    except ValueError:
        raise web.HTTPError(400) from None
    if reject_negative and value < 0:
        raise web.HTTPError(400)
    return value


def plan_byte_response(
    size: int, etag: str | None, headers: Mapping[str, str], *, weak_etag: bool = False,
) -> tuple[int, dict[str, str], tuple[int, int] | None]:
    """Plan status, validator/range headers, and inclusive slice for a single-range GET/HEAD response."""
    from mpworkspace.files import parse_byte_range

    out: dict[str, str] = {"Accept-Ranges": "bytes"}
    if etag:
        out["ETag"] = etag
        if "Range" not in headers:
            tags = [tag.strip() for tag in (headers.get("If-None-Match") or "").split(",") if tag.strip()]
            if (any(t in ("*", etag, "W/" + etag) for t in tags) if weak_etag else (etag in tags)):
                return 304, out, None
    byte_range = parse_byte_range(headers.get("Range"), size)
    if byte_range == "invalid":
        return 416, {**out, "Content-Range": f"bytes */{size}"}, None
    if byte_range is not None:
        start, end = byte_range
        length = end - start + 1
        return 206, {**out, "Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(length)}, (start, length)
    return 200, {**out, "Content-Length": str(size)}, (0, size)


def json_route(
    base_handler: type[web.RequestHandler], *, get: Callable[..., Any] | None = None,
    post: Callable[..., Any] | None = None, delete: Callable[..., Any] | None = None,
    body_limit: int | None = None, json_errors: bool = False, name: str = "RouteHandler",
) -> type[web.RequestHandler]:
    """Build a Tornado handler delegating to synchronous or asynchronous callbacks."""
    def _finish_result(handler: web.RequestHandler, result: Any) -> None:
        if result is None or handler._finished:
            return
        status, body, headers = (
            (result[0], result[1], result[2] if len(result) == 3 else None)
            if isinstance(result, tuple) and len(result) in (2, 3) and type(result[0]) is int
            else (200, result, None)
        )
        if status != 200:
            handler.set_status(status)
        for k, v in (headers or {}).items():
            handler.set_header(k, v)
        if status == 204:
            handler.finish()
        elif body is None:
            handler.set_header("Content-Type", "application/json; charset=UTF-8")
            handler.finish("null")
        else:
            handler.finish(body)

    attrs: dict[str, Any] = {}
    if body_limit is not None:
        attrs["_body_limit"] = body_limit
    if json_errors:
        attrs["_json_errors"] = True
    for verb, fn in (("get", get), ("post", post), ("delete", delete)):
        if fn is not None:
            async def _op(self, *args: Any, _fn: Any = fn, **kwargs: Any) -> None:
                result = _fn(self, *args, **kwargs)
                _finish_result(self, await result if isawaitable(result) else result)
            attrs[verb] = _op
    return type(name, (base_handler,), attrs)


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
        return is_navigation_request(self.request, default=self._navigation)

    def _check_ingress(self) -> None:
        """Apply the Fetch Metadata / Origin gate."""
        allowed, status, _ = check_browser_ingress(
            self.request.method,
            self.request.headers,
            is_navigation=self._navigation,
            policy=self.settings["workspace_ingress"],
        )
        if not allowed:
            raise web.HTTPError(status)

    async def _admit(self) -> bool:
        """Run the ingress, transport, and identity gates; False once a response was finished."""
        self._check_ingress()
        self._check_transport()
        if self._public:
            return True
        identity = await identify_with_basic(
            self,
            self.settings["workspace_auth"],
            lambda fn, pw: self._run(fn, pw),
        )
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
        self._body = prepare_bounded_body(self.request, self._body_limit)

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
        """Legacy error bodies: ``"<code>\n"`` as text; 401 carries Basic challenge only when accepted."""
        if status_code == 401:
            auth = self.settings.get("workspace_auth")
            accepts_basic = getattr(auth, "accepts_basic", None)
            if not callable(accepts_basic) or accepts_basic(self):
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

    def _validated_json(self, model: type[_ModelT], *, allow_empty: bool = False) -> _ModelT:
        """Parse the buffered JSON body and strictly validate it against ``model`` (HTTP 400 on failure)."""
        raw = self._json() if (not allow_empty or getattr(self, "_body", b"")) else {}
        try:
            return model.model_validate(raw)
        except ValidationError:
            raise web.HTTPError(400) from None

    def _query_path(self, default: str | None = None) -> str:
        path = self.get_query_argument("rel", None, strip=False)
        if path is None:
            path = self.get_query_argument("path", default, strip=False)
        if path is None:
            raise web.MissingArgumentError("rel")
        return path

    async def _stream_watch(
        self,
        subscription,
        *,
        heartbeat: float = 15.0,
        content_type: str = "text/event-stream; charset=UTF-8",
        cache_control: str | None = None,
        initial_frame: bytes | None = SseFramer.encode_comment("connected"),
        encode_event: Callable[[Any], bytes] | None = None,
        release: Callable[[], None] | None = None,
    ) -> None:
        """Stream WatchHub events over SSE with configurable framing, heartbeat, and idempotent release."""
        self._subscription = subscription
        self._sse_release = release
        self.set_header("Content-Type", content_type)
        self.set_header("X-Accel-Buffering", "no")
        if cache_control is not None:
            self.set_header("Cache-Control", cache_control)
        encoder = encode_event or (
            lambda ev: SseFramer.encode(SseEvent(id=str(ev.seq), event=ev.event, data=json.dumps(ev.data)))
        )
        try:
            if initial_frame is not None:
                self.write(initial_frame)
            await self.flush()
            while True:
                try:
                    event = await subscription.get(timeout=heartbeat)
                except TimeoutError:
                    self.write(SseFramer.encode_comment())
                else:
                    self.write(encoder(event))
                await self.flush()
        except (StopAsyncIteration, iostream.StreamClosedError):
            return
        finally:
            self._close_sse_subscription()

    def _close_sse_subscription(self) -> None:
        release = getattr(self, "_sse_release", None)
        sub = getattr(self, "_subscription", None)
        self._sse_release = None
        self._subscription = None
        if release is not None:
            release()
        elif sub is not None:
            sub.close()

    def on_connection_close(self) -> None:
        """Close any active SSE watch subscription when the client disconnects."""
        self._close_sse_subscription()
        super().on_connection_close()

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
