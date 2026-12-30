"""Shared HTTP/SSE and WebSocket relays for Workspace app mounts and sub-ports."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
import json
import logging
import re
import sys
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from tornado import iostream, routing, web, websocket
import websockets

from mpcore.credentials import CredentialBroker
from mpcore.http_guard import IngressPolicy, check_safe_next_url
from mpworkspace.auth import strip_workspace_cookies
from mpworkspace.handler_base import (
    check_browser_ingress,
    check_ws_origin_allowed,
    identify_with_basic,
    is_navigation_request,
    prepare_bounded_body,
)
from mpworkspace.proxy import assets
from mpworkspace.proxy.admin_session import WebAdminSession, is_session_set_cookie, needs_relogin
from mpworkspace.proxy.code_owner import (
    MAX_STATE_BYTES,
    CodeOwnerService,
    cancel_owner_long_poll,
    serve_owner_long_poll,
)
from mpworkspace.proxy.gate import (
    _check_subport_fetch_metadata,
    _host_allowed,
    _listener_origins,
    _subport_identity,
    login_redirect_url,
)
from mpworkspace.proxy.headers import (
    _STRIP_RESPONSE_HEADERS,
    INTEGRITY_HEADERS,
    VALIDATOR_HEADERS,
    CredentialUnavailableError,
    _build_forwarded_headers,
    _connection_tokens,
    build_ws_upstream_headers,
    copy_response_headers,
    drop_headers,
    resolve_secrets,
    secrets_needed,
)
from mpworkspace.proxy.inject import RewriteRequest, _mime, pop_query_param, rewrite_body
from mpworkspace.proxy.settings import (
    HeaderInjection,
    SubPortProxySpec,
    SubPortSettings,
    _canonical_proxy_path,
    _has_proxy_path_traversal,
)
from mpworkspace.ui_text import ui_text

CODE_INST_PARAM = "ws_code_inst"
PROXY_BODY_LIMIT = 16 * 1024 * 1024
REWRITE_BODY_LIMIT = 32 * 1024 * 1024
WS_MAX_MESSAGE_BYTES = 32 * 1024 * 1024
_CONTROL_BODY_LIMIT = MAX_STATE_BYTES + 64 * 1024
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProxyContext:
    """Everything one sub-port proxy application needs per request, fixed at construction."""

    spec: SubPortProxySpec
    settings: SubPortSettings
    rules: tuple[HeaderInjection, ...]
    auth: Any
    broker: CredentialBroker
    client: httpx.AsyncClient
    frame_policy: str
    base_origins: frozenset[str]
    code_owner: CodeOwnerService | None
    admin_session: WebAdminSession | None
    workspace_port: int | None = None
    log_mode: str = "off"
    admin_password_source: str = ""

    def ingress_for(self, request: Any) -> IngressPolicy:
        """Return the ingress policy: trusted origins plus this listener's socket-derived origins."""
        return IngressPolicy(
            allowed_origins=self.base_origins | _listener_origins(request),
            allow_cross_site_navigation=False,
        )

    def admin_session_unavailable_message(self) -> str:
        """Render the operator message when an upstream admin session cannot be obtained."""
        return assets.CATALOG.message(
            "proxy.a2a_no_session", service=self.spec.admin_label or self.spec.name,
            source=self.admin_password_source or f"proxies.admin_sessions.{self.spec.name}.password",
        )


def _proxy_target_url(upstream_url: str, uri: str, *, websocket: bool = False) -> str:
    """Append the request URI to the upstream base verbatim (a leading ``//x`` stays a path)."""
    path, _, query = uri.partition("?")
    path = path.split("#", 1)[0]
    if not path.startswith("/"):
        path = "/" + path
    up_parts = urlsplit(upstream_url)
    scheme = ("wss" if up_parts.scheme == "https" else "ws") if websocket else up_parts.scheme
    base = urlunsplit((scheme, up_parts.netloc, up_parts.path.rstrip("/"), "", ""))
    return f"{base}{path}" + (f"?{query}" if query else "")


async def _read_bounded(chunks: AsyncIterator[bytes], limit: int) -> tuple[bytes, bool]:
    """Read from a raw byte iterator until exhausted (complete) or past limit (incomplete)."""
    parts: list[bytes] = []
    total = 0
    async for chunk in chunks:
        parts.append(chunk)
        total += len(chunk)
        if total > limit:
            return b"".join(parts), False
    return b"".join(parts), True


def _diag_write(line: str) -> None:
    sys.stderr.write(line)
    sys.stderr.flush()


def _is_public_asset_request(method: str, path: str, spec: SubPortProxySpec) -> bool:
    """Allow only declared, traversal-free asset paths through the unauthenticated relay."""
    if not spec.public_assets or method not in ("GET", "HEAD") or _has_proxy_path_traversal(path):
        return False
    canonical = _canonical_proxy_path(path)
    prefix = spec.mount_prefix + "/"
    return canonical.startswith(prefix) and canonical[len(prefix):] in spec.public_assets


class _ProxyRoute:
    _request_context: ProxyContext | None = None
    _public_asset = False

    @property
    def _context(self) -> ProxyContext | None:
        return self._request_context or self.settings.get("subport")

    @property
    def ctx(self) -> ProxyContext:
        """Return the context of an admitted app mount or a sub-port listener."""
        ctx = self._context
        assert ctx is not None
        return ctx

    @property
    def _auth(self) -> Any:
        ctx = self._context
        return ctx.auth if ctx is not None else self.settings["workspace_auth"]

    def _is_navigation(self) -> bool:
        ctx = self._context
        if ctx is None or ctx.spec.loopback_only:
            return self.request.method in ("GET", "HEAD") and self.request.headers.get("Sec-Fetch-Mode") == "navigate"
        return is_navigation_request(self.request)

    def _check_ingress(self) -> tuple[bool, int, str]:
        ctx = self._context
        policy = ctx.ingress_for(self.request) if ctx is not None else IngressPolicy(
            allowed_origins=self.settings["workspace_ingress"].allowed_origins | _listener_origins(self.request),
            allow_cross_site_navigation=False,
        )
        if not _host_allowed(self.request.host, self.request.protocol, policy,
                             serve_entrance=bool(self.settings.get("serve_entrance"))):
            return False, 403, "untrusted_host"
        if ctx is None or ctx.spec.mount_prefix:
            return check_browser_ingress(self.request.method, self.request.headers,
                                         is_navigation=self._is_navigation(), policy=policy)
        return _check_subport_fetch_metadata(self.request.method, self.request.headers, spec=ctx.spec, policy=policy)

    def _uri(self) -> str:
        uri = self.request.uri or "/"
        spec = self.ctx.spec
        return uri.removeprefix(spec.mount_prefix) if spec.strip_prefix else uri

    async def _resolve_identity(self) -> bytes | None:
        ctx = self._context
        if self.settings.get("serve_entrance") and (ctx is None or ctx.spec.loopback_only):
            return self._auth.identify(self)
        return await identify_with_basic(self, self._auth, asyncio.to_thread)


class _SubPortBaseHandler(_ProxyRoute, web.RequestHandler):
    _error_text: str | None = None

    def set_default_headers(self) -> None:
        """Apply nosniff and the built-in frame-ancestors policy."""
        self.set_header("X-Content-Type-Options", "nosniff")
        ctx = self.settings.get("subport")
        if ctx is not None and ctx.frame_policy:
            self.set_header("Content-Security-Policy", ctx.frame_policy)

    def compute_etag(self) -> str | None:
        """Disable Tornado's own ETag negotiation; proxied validators belong to the upstream."""
        return None

    def _deny(self, status_code: int, text: str | None) -> None:
        self._error_text = text
        raise web.HTTPError(status_code)

    def _diag(self, authed: bool) -> None:
        ctx = self._context
        if ctx is None or ctx.log_mode == "off":
            return
        mode = ctx.log_mode
        request = self.request
        dest = request.headers.get("Sec-Fetch-Dest")
        if mode == "all" or not authed or self._finished or dest in ("document", "iframe") \
                or request.method not in ("GET", "HEAD"):
            _diag_write(f"[proxy] {request.method} {(request.uri or '')[:60]} from={request.remote_ip} "
                        f"dest={dest} auth={'yes' if authed else 'NO'} finished={self._finished}\n")

    async def _admit(self) -> bool:
        """Fetch Metadata / embed-only gate, then identity; unauthenticated navigations go to the login page."""
        ctx = self._context
        allowed, status_code, reason = self._check_ingress()
        if not allowed:
            if ctx is not None and reason != "untrusted_host":
                self._diag(_subport_identity(self, ctx.auth))
            self._deny(status_code, "" if reason.startswith("embed_only") else assets.CATALOG.message("proxy.forbidden"))
        if ctx is not None and _is_public_asset_request(self.request.method, self.request.path, ctx.spec):
            self._public_asset = True
            return True
        identity = await self._resolve_identity()
        if identity:
            self.current_user = identity
            self._diag(True)
            return True
        if self._is_navigation():
            if ctx is None or ctx.spec.mount_prefix:
                target = "/login?" + urlencode({"next": check_safe_next_url(self.request.uri or "/")})
            else:
                target = login_redirect_url(self.request, workspace_port=ctx.workspace_port,
                                            serve_entrance=bool(self.settings.get("serve_entrance")))
            if target is not None:
                self.redirect(target)
                self._diag(False)
                return False
        self._diag(False)
        raise web.HTTPError(401)

    async def prepare(self) -> None:
        """Enforce Fetch Metadata, the embed-only rule, and workspace identity."""
        await self._admit()

    def write_error(self, status_code: int, **kwargs: Any) -> None:
        """Legacy plain-text errors: Basic challenge on 401, ``forbidden`` from the gate, else the status code."""
        self.set_header("Content-Type", "text/plain; charset=UTF-8")
        self.set_header("Cache-Control", "no-store")
        if status_code == 401:
            accepts_basic = getattr(self._auth, "accepts_basic", None)
            if not callable(accepts_basic) or accepts_basic(self):
                self.set_header("WWW-Authenticate", 'Basic realm="Workspace"')
            self.finish(ui_text("auth.required"))
            return
        text = self._error_text
        self.finish(text if text is not None else f"{status_code}\n")

    def _fail_text(self, status_code: int, message: str) -> None:
        self.set_status(status_code)
        self.set_header("Content-Type", "text/plain; charset=UTF-8")
        self.set_header("Cache-Control", "no-store")
        self.finish(message)


class _CodeControlHandler(_SubPortBaseHandler):
    _wait_task: asyncio.Future[dict[str, Any]] | None = None

    async def prepare(self) -> None:
        """Gate the request and cap control-request bodies."""
        if not await self._admit():
            return
        if self.request.method == "POST" and len(self.request.body or b"") > _CONTROL_BODY_LIMIT:
            raise web.HTTPError(413)

    def on_connection_close(self) -> None:
        """Abandon a pending owner long poll when the browser disconnects."""
        cancel_owner_long_poll(self)

    def _reply(self, payload: Mapping[str, Any]) -> None:
        self.set_header("Cache-Control", "no-store")
        self.finish(dict(payload))

    async def get(self, action: str) -> None:
        """Serve the legacy owner long poll and the displaced/closed placeholder pages."""
        owner = self.ctx.code_owner
        assert owner is not None
        if action == "evicted":
            self.set_header("Content-Type", "text/html; charset=utf-8")
            closed = self.get_query_argument("closed", "") == "1"
            self.finish(assets.CATALOG.message("code.closed_page" if closed else "code.evicted_page"))
            return
        if action != "owner":
            raise web.HTTPError(404)
        reply = await serve_owner_long_poll(self, owner)
        if reply is not None:
            self._reply(reply)

    async def post(self, action: str) -> None:
        """Handle claim (with bounded handover), state upload, and release notices (legacy replies)."""
        owner = self.ctx.code_owner
        assert owner is not None
        try:
            body = json.loads(self.request.body or b"{}")
        except ValueError:
            raise web.HTTPError(400) from None
        if not isinstance(body, dict) or not isinstance(body.get("inst"), str):
            raise web.HTTPError(400)
        inst = body["inst"]
        try:
            if action == "claim":
                self._reply(await owner.claim_with_handover(inst))
                return
            if action == "state":
                final = bool(body.get("final", "state" in body))
                if not (owner.is_owner(inst) or (final and owner.accepts_state(inst))):
                    owner.owner_status(inst)
                    self._reply({"ok": False})
                    return
                payload, final = _state_upload(body)
                saved = await asyncio.to_thread(owner.save_state, inst, payload, final=final)
                self._reply({"ok": saved})
                return
            if action == "released":
                await asyncio.to_thread(owner.mark_released, inst)
                self._reply({"ok": True})
                return
        except ValueError:
            raise web.HTTPError(400) from None
        raise web.HTTPError(404)


def _state_upload(body: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    """Accept the page script's flat upload or a nested ``state`` object; return (payload, final)."""
    if "state" in body:
        payload = body["state"]
        if not isinstance(payload, Mapping):
            raise ValueError("state must be a JSON object.")
        return payload, bool(body.get("final", True))
    rows, key, browser, db = body.get("rows"), body.get("key"), body.get("browser"), body.get("db")
    if not isinstance(rows, list) or not all(isinstance(x, str) for x in (key, browser, db)):
        raise ValueError("state upload requires rows, key, browser, and db.")
    return {"key": key, "browser": browser, "db": db, "rows": rows}, bool(body.get("final"))


@web.stream_request_body
class _HttpProxyHandler(_SubPortBaseHandler):
    SUPPORTED_METHODS = ("GET", "HEAD", "POST", "DELETE", "PATCH", "PUT", "OPTIONS")

    def initialize(self) -> None:
        """Reset per-request relay state."""
        self._body = bytearray()
        self._gone = asyncio.Event()

    async def prepare(self) -> None:
        """Gate the request and bound the streamed request body (16 MiB, the legacy buffer cap)."""
        if not await self._admit():
            return
        ctx = self._context
        if ctx is None:
            raise web.HTTPError(404)
        if self.request.path == ctx.spec.mount_prefix:
            target = ctx.spec.mount_prefix + "/"
            if self.request.query:
                target += "?" + self.request.query
            self.redirect(target, status=308)
            return
        self._body = prepare_bounded_body(self.request, PROXY_BODY_LIMIT)

    def data_received(self, chunk: bytes) -> None:
        """Accumulate the request body up to the proxy limit."""
        if self._finished:
            return
        if len(self._body) + len(chunk) > PROXY_BODY_LIMIT:
            self.send_error(413)
        else:
            self._body.extend(chunk)

    def on_connection_close(self) -> None:
        """Signal streaming relays that the browser went away."""
        self._gone.set()

    async def get(self, *_args: Any) -> None:
        """Relay any supported method to the upstream with name-selected injections."""
        try:
            await self._proxy()
        except CredentialUnavailableError as exc:
            _LOG.warning("sub-port %s: %s", self.ctx.spec.name, exc)
            if not self._headers_written:
                self._fail_text(503, f"{exc}\n")

    post = put = patch = delete = head = options = get

    async def _proxy(self) -> None:
        ctx = self.ctx
        spec = ctx.spec
        request = self.request
        path = request.path
        uri = self._uri()
        if _has_proxy_path_traversal(path):
            self._fail_text(400, "invalid path\n")
            return
        norm_path = _canonical_proxy_path(path)
        accept = request.headers.get("Accept") or ""
        if spec.name == "code":
            _, uri = pop_query_param(uri, CODE_INST_PARAM)
        seed_ref = ctx.settings.cpa_management_key if spec.name == "cpa" and ctx.settings.cpa_auto_login else None
        refs = list(secrets_needed(ctx.rules, norm_path, websocket=False))
        if seed_ref is not None and seed_ref not in refs:
            refs.append(seed_ref)
        resolved = await resolve_secrets(ctx.broker, refs)
        seed = resolved.get(seed_ref) if seed_ref is not None else None
        rewrite = RewriteRequest(
            name=spec.name, method=request.method, path=norm_path, uri=request.uri or "/",
            cpa_seed_key=seed.reveal() if seed is not None else None,
        )
        keep_cookie = not self._public_asset and ctx.admin_session is None and spec.forward_cookies
        headers = _build_forwarded_headers(
            request.headers, spec, ctx.broker, path=norm_path, rules=ctx.rules, resolved=resolved,
            strip_forwarded=spec.name == "cpa" or spec.loopback_only, keep_cookie=keep_cookie,
            strip_authorization=spec.strip_authorization or self._public_asset,
        )
        drop_headers(headers, rewrite.conditional_headers_to_drop(accept, request.headers.get("Sec-Fetch-Dest") or ""))
        target = _proxy_target_url(spec.upstream_url, uri)
        token = ""
        if ctx.admin_session is not None:
            token = await self._admin_session(headers)
            if not token:
                self._fail_text(503, ctx.admin_session_unavailable_message())
                return
        wants_admin_events = ctx.admin_session is not None and "text/event-stream" in accept.lower()
        try:
            async with asyncio.timeout(ctx.settings.request_timeout_s) as deadline:
                await self._exchange(target, headers, rewrite, token, wants_admin_events=wants_admin_events, deadline=deadline)
        except TimeoutError as exc:
            if not self._headers_written:
                self._fail_text(502, assets.CATALOG.message("proxy.upstream_unreachable", error=type(exc).__name__))
            elif not self._finished:
                self.finish()

    async def _admin_session(self, headers: dict[str, str], *, force: bool = False, stale: str = "") -> str:
        assert self.ctx.admin_session is not None
        try:
            token = await self.ctx.admin_session.session(force=force, stale=stale)
        except (OSError, ValueError) as exc:
            raise CredentialUnavailableError(f"{self.ctx.spec.name} admin credentials", exc) from None
        # Admin upstreams compare Origin with Host, so relay the browser's Host. Browser
        # cookies were already dropped; only the server-held session is sent.
        headers["Host"] = self.request.host
        if token:
            headers["Cookie"] = self.ctx.admin_session.cookie_header(token)
        return token

    async def _open(self, target: str, headers: Mapping[str, str], *, wants_events: bool) -> httpx.Response:
        body = bytes(self._body) if self._body and self.request.method in _BODY_METHODS else None
        client = self.ctx.client
        timeout = (httpx.Timeout(**{**client.timeout.as_dict(), "read": None})
                   if wants_events else httpx.USE_CLIENT_DEFAULT)
        req = client.build_request(self.request.method, target, headers=headers, content=body, timeout=timeout)
        return await client.send(req, stream=True)

    def _unreachable(self, exc: BaseException) -> None:
        self._fail_text(502, assets.CATALOG.message("proxy.upstream_unreachable", error=type(exc).__name__))

    async def _exchange(
        self,
        target: str,
        headers: dict[str, str],
        rewrite: RewriteRequest,
        token: str,
        *,
        wants_admin_events: bool,
        deadline: asyncio.Timeout,
    ) -> None:
        ctx = self.ctx
        admin = ctx.admin_session
        wants_events = wants_admin_events or ctx.spec.loopback_only
        try:
            resp = await self._open(target, headers, wants_events=wants_events)
        except httpx.HTTPError as exc:
            self._unreachable(exc)
            return
        try:
            chunks = resp.aiter_raw()
            buffered, complete = b"", False
            if admin is not None and token:
                stale = False
                status = resp.status_code
                if wants_admin_events:
                    stale = status == 401
                elif status == 401 or (rewrite.path == admin.profile.session_path and status == 200):
                    buffered, complete = await _read_bounded(chunks, REWRITE_BODY_LIMIT)
                    stale = complete and needs_relogin(rewrite.path, status, buffered, profile=admin.profile)
                if stale:
                    fresh = await self._admin_session(headers, force=True, stale=token)
                    if fresh:
                        await resp.aclose()
                        try:
                            resp = await self._open(target, headers, wants_events=wants_events)
                        except httpx.HTTPError as exc:
                            self._unreachable(exc)
                            return
                        chunks = resp.aiter_raw()
                        buffered, complete = b"", False
                    elif wants_admin_events:
                        self.set_status(502)
                        self.finish()
                        return
            is_sse_stream = resp.is_success and _mime(resp.headers.get("content-type", "")) == "text/event-stream"
            admin_events = wants_admin_events and is_sse_stream
            app_events = ctx.spec.loopback_only and is_sse_stream
            if admin_events or app_events:
                # Header arrival and non-SSE bodies retain the normal request deadline.
                deadline.reschedule(None)
            limit = ctx.settings.admin_stream_max_seconds if admin_events else ctx.spec.stream_max_seconds
            await self._respond(resp, chunks, rewrite, buffered, complete,
                                events=admin_events or app_events, max_seconds=limit)
        except httpx.HTTPError as exc:
            if not self._headers_written:
                self._unreachable(exc)
            elif not self._finished:
                self.finish()
        finally:
            await resp.aclose()

    async def _respond(
        self,
        resp: httpx.Response,
        chunks: AsyncIterator[bytes],
        rewrite: RewriteRequest,
        buffered: bytes,
        complete: bool,
        *,
        events: bool,
        max_seconds: float | None,
    ) -> None:
        status = resp.status_code
        content_type = resp.headers.get("content-type") or ""
        if self._public_asset and _mime(content_type) in ("text/html", "application/xhtml+xml"):
            self._fail_text(404, "not found\n")
            return
        content_encoding = resp.headers.get("content-encoding")
        if not complete and not buffered and rewrite.wants_body(status, content_type, content_encoding):
            buffered, complete = await _read_bounded(chunks, REWRITE_BODY_LIMIT)
        no_store = rewrite.always_no_store
        drop_integrity = False
        if complete:
            result = rewrite_body(rewrite, status, content_type, content_encoding, buffered)
            buffered, no_store, drop_integrity = result.body, result.no_store, result.drop_integrity
        sse = "text/event-stream" in content_type.lower()
        self._emit_head(resp, no_store=no_store, drop_integrity=drop_integrity, events=events)
        if buffered:
            self.write(buffered)
        if not complete:
            if not await self._pump(chunks, watch_close=sse or events, max_seconds=max_seconds if events else None):
                return
        if not self._finished:
            self.finish()

    def _emit_head(self, resp: httpx.Response, *, no_store: bool, drop_integrity: bool, events: bool) -> None:
        self.set_status(resp.status_code)
        pairs = resp.headers.multi_items()
        drop = set(_STRIP_RESPONSE_HEADERS | _connection_tokens(pairs))
        if no_store:
            drop |= VALIDATOR_HEADERS
        if drop_integrity:
            drop |= INTEGRITY_HEADERS
        admin = self.ctx.admin_session
        skip = (lambda key, value: key == "set-cookie" and is_session_set_cookie(value, profile=admin.profile)) \
            if admin is not None else None
        self.clear_header("Content-Type")
        spec = self.ctx.spec
        copy_response_headers(self, pairs, drop, skip=skip, mount_prefix=spec.mount_prefix,
                              strip_prefix=spec.strip_prefix, public_asset=self._public_asset)
        if self.ctx.frame_policy:
            self.set_header("Content-Security-Policy", self.ctx.frame_policy)
        if no_store or events:
            self.set_header("Cache-Control", "no-store")
        if events:
            self.set_header("X-Accel-Buffering", "no")

    async def _pump(self, chunks: AsyncIterator[bytes], *, watch_close: bool, max_seconds: float | None) -> bool:
        """Relay remaining bytes; return False when the browser went away."""

        async def relay() -> None:
            async for chunk in chunks:
                if chunk:
                    self.write(chunk)
                    await self.flush()

        try:
            if not watch_close and max_seconds is None:
                await relay()
                return True
            relay_task = asyncio.ensure_future(relay())
            gone_task = asyncio.ensure_future(self._gone.wait())
            try:
                done, _ = await asyncio.wait(
                    {relay_task, gone_task}, timeout=max_seconds, return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (relay_task, gone_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(relay_task, gone_task, return_exceptions=True)
            if relay_task in done:
                relay_task.result()
            return not self._gone.is_set()
        except iostream.StreamClosedError:
            return False


class _WsProxyHandler(_ProxyRoute, websocket.WebSocketHandler):
    def initialize(self) -> None:
        """Reset per-connection relay state."""
        self._upstream_ws: Any = None
        self._pump_task: asyncio.Task[None] | None = None
        self._code_tag: str | None = None
        self._closed = False
        self._socket_origins: frozenset[str] = frozenset()

    def prepare(self) -> None:
        """Snapshot the listener socket's origins before Tornado detaches request.connection on upgrade."""
        self._socket_origins = _listener_origins(self.request)

    def check_origin(self, origin: str) -> bool:
        """Require a trusted or listener-derived Origin; the Host header is ignored."""
        ctx = self._context
        origins = ctx.base_origins if ctx is not None else self.settings["workspace_ingress"].allowed_origins
        return check_ws_origin_allowed({"Origin": origin}, origins | (self._socket_origins or _listener_origins(self.request)))

    def _check_cross_origin(self, check: Any) -> str | None:
        """Always consult check_origin when Origin is present; ignore Host and Sec-Fetch-Site.

        Tornado 6.5.7's default _check_cross_origin short-circuits on ``Sec-Fetch-Site: same-origin``
        or ``Origin == Host``, which lets DNS rebinding bypass check_origin. When Origin is absent,
        allow the upgrade to reach open() so _origin_denied() closes with legacy code 4403.
        """
        origin = self.request.headers.get("Origin")
        if origin is None:
            return None
        return None if check(origin) else f"Origin {origin!r} not allowed"

    def _origin_denied(self) -> bool:
        """Close 4403 when the Origin is missing or untrusted (Tornado skips check_origin without one)."""
        origin = self.request.headers.get("Origin") or self.request.headers.get("Sec-Websocket-Origin")
        if not origin or not self.check_origin(origin):
            self.close(code=4403, reason="bad origin")
            return True
        return False

    def _admit_code_instance(self, inst: str) -> bool:
        """Legacy admission: untagged sockets and an unclaimed layer pass; another owner's tag is refused."""
        owner = self.ctx.code_owner
        if owner is None:
            return True
        if not owner.admits_socket(inst):
            return False
        self._code_tag = inst
        owner.register_socket(inst, self)
        # Re-check after registering so a takeover racing the first check cannot leak a socket.
        if not owner.admits_socket(inst):
            owner.unregister_socket(inst, self)
            self._code_tag = None
            return False
        return True

    async def open(self, *_args: Any) -> None:
        """Gate (4403 Origin, 4401 identity), then connect upstream with name-selected injections."""
        if self._origin_denied():
            return
        if not _subport_identity(self, self._auth):
            self.close(code=4401, reason="unauthorized")
            return
        ctx = self._context
        if ctx is None:
            self.close(code=4404, reason="not found")
            return
        uri = self._uri()
        if ctx.spec.name == "code":
            inst, uri = pop_query_param(uri, CODE_INST_PARAM)
            if not self._admit_code_instance(inst):
                self.close(code=4409, reason="taken over")
                return
        path = self.request.path
        if _has_proxy_path_traversal(path):
            self._release_code_instance()
            self.close(code=4400, reason="invalid path")
            return
        norm_path = _canonical_proxy_path(path)
        try:
            resolved = await resolve_secrets(ctx.broker, secrets_needed(ctx.rules, norm_path, websocket=True))
            cookie = None
            if ctx.admin_session is not None:
                cookie = await self._admin_cookie()
                if not cookie:
                    self.close(code=1011, reason="Upstream admin session unavailable.")
                    return
            elif ctx.spec.forward_cookies:
                cookie = strip_workspace_cookies(self.request.headers.get("Cookie") or "") or None
        except CredentialUnavailableError as exc:
            _LOG.warning("sub-port %s websocket: %s", ctx.spec.name, exc)
            self._release_code_instance()
            self.close(code=1011, reason="Upstream credential unavailable.")
            return
        headers = build_ws_upstream_headers(ctx.rules, ctx.broker, norm_path, resolved=resolved, cookie=cookie)
        connect_address: dict[str, Any] = {}
        if ctx.spec.loopback_only:
            # Pin the validated WebApp endpoint; websockets refuses cross-origin redirects when pinned.
            up_parts = urlsplit(ctx.spec.upstream_url)
            connect_address = {"host": up_parts.hostname, "port": up_parts.port or (443 if up_parts.scheme == "https" else 80)}
        try:
            upstream = await websockets.connect(
                _proxy_target_url(ctx.spec.upstream_url, uri, websocket=True),
                additional_headers=headers,
                open_timeout=10.0,
                close_timeout=5.0,
                ping_interval=30.0,
                ping_timeout=30.0,
                max_size=WS_MAX_MESSAGE_BYTES,
                proxy=None,
                **connect_address,
            )
        except Exception:
            self._release_code_instance()
            if not self._closed:
                self.close(code=4502, reason="upstream unreachable")
            return
        if self._closed:
            # The browser left (or was displaced) while the upstream handshake was pending.
            await upstream.close()
            return
        self._upstream_ws = upstream
        self._pump_task = asyncio.create_task(self._pump_upstream())

    async def _admin_cookie(self) -> str | None:
        assert self.ctx.admin_session is not None
        try:
            token = await self.ctx.admin_session.session()
        except (OSError, ValueError) as exc:
            raise CredentialUnavailableError(f"{self.ctx.spec.name} admin credentials", exc) from None
        return self.ctx.admin_session.cookie_header(token) if token else None

    def _release_code_instance(self) -> None:
        if self._code_tag is not None and self.ctx.code_owner is not None:
            self.ctx.code_owner.unregister_socket(self._code_tag, self)
            self._code_tag = None

    async def _pump_upstream(self) -> None:
        upstream = self._upstream_ws
        assert upstream is not None
        try:
            async for payload in upstream:
                if self.ws_connection is None or self.ws_connection.is_closing():
                    break
                await self.write_message(payload, binary=isinstance(payload, (bytes, bytearray)))
        except (websocket.WebSocketClosedError, websockets.ConnectionClosed, asyncio.CancelledError):
            pass
        finally:
            if self.ws_connection is not None and not self.ws_connection.is_closing():
                self.close(code=1000, reason="Upstream closed.")
            await upstream.close()

    async def on_message(self, message: str | bytes) -> None:
        """Relay a browser frame upstream (displacement is enforced by the owner's drop_sockets)."""
        if self._upstream_ws is None:
            return
        try:
            await self._upstream_ws.send(message)
        except websockets.ConnectionClosed:
            self.close(code=1011, reason="Upstream WebSocket closed.")

    def on_close(self) -> None:
        """Tear down the upstream connection and code-owner registration."""
        self._closed = True
        self._release_code_instance()
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
        if self._upstream_ws is not None:
            upstream = self._upstream_ws
            self._upstream_ws = None
            try:
                asyncio.get_running_loop().create_task(upstream.close())
            except RuntimeError:
                pass


def _path_app_context(handler: web.RequestHandler, slug: str) -> ProxyContext | None:
    """Resolve a mounted app against the live registry and Workspace ingress policy."""
    settings = handler.settings
    app = settings["workspace_web_apps"].get_path_app(slug)
    if app is None:
        return None
    proxy_settings = settings["workspace_app_proxy_settings"]
    return ProxyContext(
        spec=app.proxy_spec(), settings=proxy_settings, rules=(), auth=settings["workspace_auth"],
        broker=settings["workspace_app_broker"], client=settings["workspace_app_proxy_client"],
        frame_policy="frame-ancestors 'self'", base_origins=settings["workspace_ingress"].allowed_origins,
        code_owner=None, admin_session=None, workspace_port=settings["workspace_config"].public_port,
        log_mode=proxy_settings.proxy_log_mode(),
    )


class _AppHttpProxyHandler(_HttpProxyHandler):
    async def prepare(self) -> None:
        self._request_context = _path_app_context(self, self.path_args[0])
        await super().prepare()


class _AppWsProxyHandler(_WsProxyHandler):
    def _check_cross_origin(self, check: Any) -> str | None:
        # The app route expresses origin failures uniformly as 4403 in open().
        return None

    async def open(self, *_args: Any) -> None:
        slug = self.request.path.removeprefix("/apps/").partition("/")[0]
        self._request_context = _path_app_context(self, slug)
        await super().open()


class _WsUpgradeMatcher(routing.Matcher):
    def match(self, request: Any) -> dict[str, Any] | None:
        """Route requests carrying Upgrade: websocket (any path) to the WebSocket relay."""
        if (request.headers.get("Upgrade") or "").strip().lower() == "websocket":
            return {"path_args": [request.path]}
        return None


class _PathWsUpgradeMatcher(_WsUpgradeMatcher):
    def __init__(self, prefix: str = "/apps/") -> None:
        self.prefix = prefix
        self.regex = re.compile(rf"^{re.escape(prefix)}.*$")

    def match(self, request: Any) -> dict[str, Any] | None:
        return super().match(request) if request.path.startswith(self.prefix) else None
