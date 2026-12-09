"""Real async httpx streaming upstream transport with egress enforcement and credential isolation."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import time
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx
from httpx._transports.default import AsyncResponseStream, map_httpcore_exceptions

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.http_guard import EgressDecision, EgressPolicy, ResolverFn, resolve_egress_url

from .config import CandidateSpec
from .executor import UpstreamResponse
from .failures import UpstreamFailure, classify_http_failure
from .providers import ProviderRequest

_DEFAULT_MAX_ERROR_BYTES = 262_144
_DEFAULT_MAX_JSON_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_POOLS = 64
_PROVIDER_AUTH_HEADERS = {"claude_native": "x-api-key", "aistudio": "x-goog-api-key"}
_AUTH_HEADERS = frozenset({"authorization", "x-api-key", "x-goog-api-key"})


class EgressDeniedError(PermissionError):
    """Raised before dialing or resolving credentials when an upstream URL fails egress policy."""

    retryable = False
    credential_unavailable = False

    def __init__(self, reason: str) -> None:
        super().__init__(f"Upstream egress denied: {reason}")
        self.reason = reason


class CredentialUnavailableError(PermissionError):
    """Raised when a required upstream credential is forbidden, unregistered, insecure, or absent."""

    retryable = False
    credential_unavailable = True


class UpstreamRedirectError(RuntimeError):
    """Raised when an upstream replies with an HTTP redirect, which is never followed."""

    retryable = False

    def __init__(self, status_code: int) -> None:
        super().__init__(f"Upstream redirect refused (HTTP {status_code}).")
        self.status_code = status_code


class UpstreamHttpError(RuntimeError):
    """Sanitized wrapper carrying a classified non-2xx failure without raw secret exposure."""

    def __init__(self, failure: UpstreamFailure) -> None:
        super().__init__(failure.safe_message or failure.category)
        self.failure = failure


def _validate_positive_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number.")
    number = float(value)
    if not math.isfinite(number) or number <= 0.0:
        raise ValueError(f"{name} must be a positive finite number.")
    return number


def _validate_timeout_budget(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout must be a finite number.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("timeout must be a finite number.")
    if number <= 0.0:
        raise TimeoutError("upstream_timeout")
    return number


def _validate_secret_header_value(raw: str) -> str:
    if not raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("Resolved credential is not a valid HTTP header value.")
    return raw


def _harden_secret_ref(ref: SecretRef) -> SecretRef:
    if ref.source == "env" or ref.require_mode_0600:
        return ref
    return ref.model_copy(update={"require_mode_0600": True})


def _normalize_ascii_host(host: str) -> str:
    stripped = host.strip().rstrip(".")
    if not stripped:
        return ""
    if ":" in stripped:
        return stripped.lower()
    encoded: str | None = None
    try:
        encoded = stripped.encode("idna").decode("ascii").lower()
    except UnicodeError:
        encoded = None
    if encoded is None:
        raise EgressDeniedError("invalid_idn_hostname")
    return encoded


def _candidate_matches_url(candidate: CandidateSpec, decision: EgressDecision) -> bool:
    parts = urlsplit(candidate.base_url.strip())
    cand_scheme = parts.scheme.lower()
    cand_host = _normalize_ascii_host(parts.hostname or "")
    default_port = 443 if cand_scheme == "https" else 80 if cand_scheme == "http" else None
    cand_port = parts.port if parts.port is not None else default_port
    if (cand_scheme, cand_host, cand_port) != (
        decision.scheme,
        _normalize_ascii_host(decision.hostname),
        decision.port,
    ):
        return False
    base_path = parts.path.rstrip("/")
    if not base_path:
        return True
    req_path = urlsplit(decision.url).path
    return req_path == base_path or req_path.startswith(base_path + "/")


def _contains_header_ctl(text: str) -> bool:
    return "\r" in text or "\n" in text or "\x00" in text


def _has_supported_content_encoding(response: httpx.Response) -> bool:
    values = response.headers.get_list("content-encoding", split_commas=True)
    for token in values:
        if token.strip().lower() not in ("", "identity"):
            return False
    return True


async def _shielded_aclose(resource: Any) -> None:
    with anyio.CancelScope(shield=True):
        await resource.aclose()


def _raise_transport_error(error_kind: str | None) -> None:
    if error_kind == "timeout":
        raise TimeoutError("upstream_timeout")
    if error_kind == "transport":
        raise OSError("upstream_transport_error")


def _build_pinned_async_transport(
    decision: EgressDecision,
    *,
    verify: Any = True,
    backend_factory: Callable[[], httpcore.AsyncNetworkBackend] | None = None,
) -> httpx.AsyncBaseTransport:
    if not decision.allowed or not decision.resolved_ips or not decision.hostname or decision.port is None:
        raise EgressDeniedError(decision.reason or "invalid_egress_decision")

    expected_host = _normalize_ascii_host(decision.hostname)
    base_backend = backend_factory() if backend_factory is not None else httpcore.AnyIOBackend()

    class _PinnedAsyncBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            if _normalize_ascii_host(host) != expected_host or port != decision.port:
                raise httpcore.ConnectError("Pinned async egress transport refused unapproved host or port.")
            deadline = (time.monotonic() + timeout) if timeout is not None else None
            last_exc: Exception | None = None
            for ip in decision.resolved_ips:
                attempt_timeout: float | None = None
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise httpcore.ConnectTimeout("Pinned async connect deadline expired.")
                    attempt_timeout = remaining
                try:
                    return await base_backend.connect_tcp(
                        ip,
                        port,
                        timeout=attempt_timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except Exception as exc:
                    last_exc = exc
            raise last_exc if last_exc is not None else httpcore.ConnectError("No pinned IP accepted connection.")

        async def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            raise httpcore.ConnectError("Unix sockets are disallowed by pinned egress transport.")

        async def sleep(self, seconds: float) -> None:
            await base_backend.sleep(seconds)

    class _PinnedAsyncTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self._pool = httpcore.AsyncConnectionPool(
                ssl_context=httpx.create_ssl_context(verify=verify, trust_env=False),
                network_backend=_PinnedAsyncBackend(),
                max_connections=32,
                max_keepalive_connections=16,
                keepalive_expiry=30.0,
            )

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if not isinstance(request.stream, httpx.AsyncByteStream):
                raise RuntimeError("Request stream must be an AsyncByteStream.")
            target_host = _normalize_ascii_host(request.url.raw_host.decode("ascii"))
            default_port = 443 if request.url.scheme == "https" else 80 if request.url.scheme == "http" else None
            target_port = request.url.port or default_port
            if (
                request.url.scheme.lower() != decision.scheme
                or target_host != expected_host
                or target_port != decision.port
            ):
                raise httpx.ConnectError("Pinned async egress transport refused mismatched request target.")
            req = httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            )
            with map_httpcore_exceptions():
                resp = await self._pool.handle_async_request(req)
            return httpx.Response(
                status_code=resp.status,
                headers=resp.headers,
                stream=AsyncResponseStream(resp.stream),
                extensions=resp.extensions,
            )

        async def aclose(self) -> None:
            await self._pool.aclose()

    return _PinnedAsyncTransport()


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _has_auth_header(headers: Mapping[str, str]) -> bool:
    return any(key.lower() in _AUTH_HEADERS for key in headers)


async def _iter_raw_wire_chunks(response: httpx.Response) -> AsyncIterator[bytes]:
    if response.is_stream_consumed and hasattr(response, "_content"):
        raw = response._content
        if raw:
            yield raw
        return
    async for chunk in response.aiter_raw():
        if chunk:
            yield chunk


async def _read_stream_bytes(response: httpx.Response, limit: int, *, truncate: bool) -> bytes:
    buf = bytearray()
    async for chunk in _iter_raw_wire_chunks(response):
        room = limit - len(buf)
        if len(chunk) > room:
            if not truncate:
                raise RuntimeError("Upstream response body exceeded byte limit.")
            if room > 0:
                buf.extend(chunk[:room])
            break
        buf.extend(chunk)
        if truncate and len(buf) >= limit:
            break
    return bytes(buf)


class _ManagedByteStream:
    """Async byte stream wrapper that guarantees shielded response.aclose() on exit, error, or cancel."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response
        self._closed = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[bytes]:
        error_kind: str | None = None
        try:
            async for chunk in _iter_raw_wire_chunks(self._response):
                yield chunk
        except httpx.TimeoutException:
            error_kind = "timeout"
        except httpx.HTTPError:
            error_kind = "transport"
        finally:
            await self.aclose()
        _raise_transport_error(error_kind)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await _shielded_aclose(self._response)


class HttpxUpstreamTransport:
    """Async httpx transport enforcing egress admission, SecretRef auth injection, and zero-buffer SSE."""

    manages_candidate_credentials = True

    def __init__(
        self,
        credential_broker: CredentialBroker | None = None,
        *,
        egress_policy: EgressPolicy | None = None,
        resolver: ResolverFn | None = None,
        client: httpx.AsyncClient | None = None,
        secret_refs: Mapping[str, SecretRef] | None = None,
        candidate_specs: Mapping[tuple[str | None, str] | str, CandidateSpec] | None = None,
        forbidden_secret_names: frozenset[str] = frozenset(),
        connect_timeout_s: float = 10.0,
        read_timeout_s: float = 120.0,
        max_json_bytes: int = _DEFAULT_MAX_JSON_BYTES,
        max_error_bytes: int = _DEFAULT_MAX_ERROR_BYTES,
        max_pools: int = _DEFAULT_MAX_POOLS,
        verify: Any = True,
        backend_factory: Callable[[], httpcore.AsyncNetworkBackend] | None = None,
    ) -> None:
        self._broker = credential_broker if credential_broker is not None else CredentialBroker()
        self._policy = egress_policy if egress_policy is not None else EgressPolicy()
        self._resolver = resolver
        self._external_client = client
        self._forbidden_secret_names = frozenset(name for name in forbidden_secret_names if isinstance(name, str) and name)
        self._secret_refs: dict[str, SecretRef] = {}
        if secret_refs is not None:
            for name, ref in secret_refs.items():
                self.register_secret_ref(name, ref)
        self._candidates: dict[tuple[str | None, str], CandidateSpec] = {}
        if candidate_specs is not None:
            for key, cand in candidate_specs.items():
                if isinstance(key, tuple):
                    route_key, cand_id = key
                    if cand_id != cand.id:
                        raise ValueError("Candidate key ID must match CandidateSpec.id.")
                    self._candidates[(route_key, cand_id)] = cand
                else:
                    self._candidates[(None, key)] = cand
        self._connect_timeout_s = _validate_positive_finite(connect_timeout_s, "connect_timeout_s")
        self._read_timeout_s = _validate_positive_finite(read_timeout_s, "read_timeout_s")
        if type(max_json_bytes) is not int or max_json_bytes <= 0:
            raise ValueError("max_json_bytes must be a positive integer.")
        if type(max_error_bytes) is not int or max_error_bytes <= 0:
            raise ValueError("max_error_bytes must be a positive integer.")
        if type(max_pools) is not int or max_pools <= 0:
            raise ValueError("max_pools must be a positive integer.")
        self._max_json_bytes = max_json_bytes
        self._max_error_bytes = max_error_bytes
        self._max_pools = max_pools
        self._verify = verify
        self._backend_factory = backend_factory
        self._pools: OrderedDict[tuple[str, str, int, tuple[str, ...]], httpx.AsyncClient] = OrderedDict()
        self._active_candidate: ContextVar[tuple[str, CandidateSpec | None] | None] = ContextVar(
            f"mpgateway_active_candidate_{id(self)}",
            default=None,
        )
        self._closed = False
        self._sent_secret: ContextVar[str | None] = ContextVar(f"mpgateway_sent_secret_{id(self)}", default=None)

    def _redact(self, body: bytes) -> bytes:
        """Remove the credential sent on this task from an upstream error body echoed back to us."""
        secret = self._sent_secret.get()
        if secret and len(secret) >= 4:
            return body.replace(secret.encode("utf-8"), b"[redacted]")
        return body

    @contextmanager
    def candidate_scope(self, route_name: str, candidate: CandidateSpec | None = None) -> Iterator[None]:
        """Bind the exact route and candidate for one outbound request on the current async task."""
        token = self._active_candidate.set((route_name, candidate))
        try:
            yield
        finally:
            self._active_candidate.reset(token)

    def register_secret_ref(self, name: str, ref: SecretRef) -> None:
        """Register or update a hardened SecretRef resolved strictly on egress-approved requests."""
        if not isinstance(name, str) or not name:
            raise ValueError("Secret reference name must be a nonempty string.")
        if name in self._forbidden_secret_names or (ref.source == "env" and ref.location in self._forbidden_secret_names):
            raise PermissionError("Secret reference name is forbidden for upstream use.")
        self._secret_refs[name] = _harden_secret_ref(ref)

    def register_candidate(self, candidate: CandidateSpec, *, route_name: str | None = None) -> None:
        """Record route-scoped candidate metadata used when resolving credentials inside the transport."""
        self._candidates[(route_name, candidate.id)] = candidate

    def has_secret_ref(self, name: str) -> bool:
        """Return whether a named SecretRef has been registered on this transport."""
        return name in self._secret_refs

    def resolve_secret_by_name(self, name: str) -> SecretValue | None:
        """Resolve a registered, non-forbidden SecretRef via CredentialBroker."""
        if name in self._forbidden_secret_names:
            raise PermissionError("Secret reference name is forbidden for upstream use.")
        ref = self._secret_refs.get(name)
        if ref is None:
            return None
        if ref.source == "env" and ref.location in self._forbidden_secret_names:
            raise PermissionError("Secret reference name is forbidden for upstream use.")
        return self._broker.resolve(ref)

    def _effective_timeout(self, timeout: float | None) -> httpx.Timeout:
        if timeout is None:
            return httpx.Timeout(
                connect=self._connect_timeout_s,
                read=self._read_timeout_s,
                write=self._connect_timeout_s,
                pool=self._connect_timeout_s,
            )
        remaining = _validate_timeout_budget(timeout)
        connect = min(self._connect_timeout_s, remaining)
        read = min(self._read_timeout_s, remaining)
        return httpx.Timeout(connect=connect, read=read, write=connect, pool=connect)

    async def _validate_egress(self, url: str, *, timeout: float | None = None) -> EgressDecision:
        dns_budget = self._connect_timeout_s
        if timeout is not None:
            dns_budget = min(dns_budget, _validate_timeout_budget(timeout))
        resolve_dns = not (self._external_client is not None and self._resolver is None)
        timed_out = False
        decision: EgressDecision | None = None
        try:
            with anyio.fail_after(dns_budget):
                decision = await anyio.to_thread.run_sync(
                    lambda: resolve_egress_url(
                        url,
                        policy=self._policy,
                        resolver=self._resolver,
                        resolve_dns=resolve_dns,
                    ),
                    abandon_on_cancel=True,
                )
        except TimeoutError:
            timed_out = True
        if timed_out or decision is None:
            raise TimeoutError("upstream_timeout")
        if not decision.allowed:
            raise EgressDeniedError(decision.reason)
        return decision

    def _resolve_candidate_for_request(
        self,
        req: ProviderRequest,
        decision: EgressDecision,
    ) -> CandidateSpec | None:
        active = self._active_candidate.get()
        if active is not None:
            route_name, bound_candidate = active
            if bound_candidate is not None:
                if bound_candidate.id != req.candidate_id or not _candidate_matches_url(bound_candidate, decision):
                    raise EgressDeniedError("candidate_target_mismatch")
                return bound_candidate
            candidate = self._candidates.get((route_name, req.candidate_id))
            if candidate is not None and not _candidate_matches_url(candidate, decision):
                raise EgressDeniedError("candidate_target_mismatch")
            return candidate
        candidate = self._candidates.get((None, req.candidate_id))
        if candidate is not None and not _candidate_matches_url(candidate, decision):
            raise EgressDeniedError("candidate_target_mismatch")
        return candidate

    async def _resolve_candidate_secret(self, candidate: CandidateSpec) -> str | None:
        if candidate.secret_ref_name is None:
            return None
        ref_name = candidate.secret_ref_name
        if ref_name in self._forbidden_secret_names:
            raise CredentialUnavailableError("Upstream credential reference is forbidden.")
        ref = self._secret_refs.get(ref_name)
        if ref is None:
            raise CredentialUnavailableError("Upstream credential reference is not registered.")
        if ref.source == "env" and ref.location in self._forbidden_secret_names:
            raise CredentialUnavailableError("Upstream credential reference is forbidden.")
        failed = False
        secret_value: SecretValue | None = None
        try:
            secret_value = await anyio.to_thread.run_sync(self._broker.resolve, ref)
        except Exception:
            failed = True
        if failed or secret_value is None:
            raise CredentialUnavailableError("Upstream credential is not available.")
        return _validate_secret_header_value(secret_value.reveal())

    async def _prepare_headers(
        self,
        req: ProviderRequest,
        decision: EgressDecision,
        *,
        streaming: bool,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        for raw_key, raw_value in req.headers.items():
            key = str(raw_key)
            value = str(raw_value)
            if not key or _contains_header_ctl(key) or _contains_header_ctl(value):
                raise ValueError("Header names and values must not contain CR, LF, or NUL bytes.")
            if key.lower() == "host":
                continue
            headers[key] = value
        if _header_value(headers, "content-type") is None:
            headers["content-type"] = "application/json"
        if streaming and _header_value(headers, "accept") is None:
            headers["accept"] = "text/event-stream"
        if _header_value(headers, "accept-encoding") is None:
            headers["accept-encoding"] = "identity"

        candidate = self._resolve_candidate_for_request(req, decision)
        if candidate is not None and not _has_auth_header(headers):
            raw_secret = await self._resolve_candidate_secret(candidate)
            if raw_secret is not None:
                self._sent_secret.set(raw_secret)
                header_name = _PROVIDER_AUTH_HEADERS.get(candidate.provider)
                if header_name is not None:
                    headers[header_name] = raw_secret
                else:
                    headers["authorization"] = f"Bearer {raw_secret}"
                    if candidate.native_claude or (candidate.provider == "anthropic" and req.dialect == "anthropic"):
                        headers["x-api-key"] = raw_secret
        return headers

    async def _client_for(self, decision: EgressDecision) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._closed:
            raise RuntimeError("HttpxUpstreamTransport has been closed.")
        if decision.port is None or not decision.resolved_ips:
            raise EgressDeniedError("missing_resolved_ips")
        key = (
            decision.scheme,
            _normalize_ascii_host(decision.hostname),
            decision.port,
            tuple(sorted(decision.resolved_ips)),
        )
        client = self._pools.get(key)
        if client is not None:
            self._pools.move_to_end(key)
            return client
        pinned = _build_pinned_async_transport(
            decision,
            verify=self._verify,
            backend_factory=self._backend_factory,
        )
        client = httpx.AsyncClient(
            transport=pinned,
            follow_redirects=False,
            trust_env=False,
        )
        self._pools[key] = client
        while len(self._pools) > self._max_pools:
            _, evicted = self._pools.popitem(last=False)
            try:
                await _shielded_aclose(evicted)
            except Exception:
                pass
        return client

    async def _dispatch(self, req: ProviderRequest, timeout: float | None, *, streaming: bool) -> httpx.Response:
        started = time.monotonic() if timeout is not None else None
        # Step 1: Fail closed on egress BEFORE resolving credentials or opening any socket.
        decision = await self._validate_egress(req.url, timeout=timeout)
        remaining_timeout = (timeout - (time.monotonic() - started)) if (timeout is not None and started is not None) else None
        effective_timeout = self._effective_timeout(remaining_timeout)
        # Step 2: Inject auth headers strictly after egress approval.
        headers = await self._prepare_headers(req, decision, streaming=streaming)
        client = await self._client_for(decision)
        payload_bytes = json.dumps(req.body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request: httpx.Request | None = client.build_request(
            "POST",
            decision.url,
            content=payload_bytes,
            headers=headers,
            timeout=effective_timeout,
        )
        error_kind: str | None = None
        response: httpx.Response | None = None
        try:
            response = await client.send(request, stream=True, follow_redirects=False)
        except httpx.TimeoutException:
            error_kind = "timeout"
        except httpx.HTTPError:
            error_kind = "transport"
        request = None
        headers = {}
        _raise_transport_error(error_kind)
        assert response is not None
        if 300 <= response.status_code < 400:
            status_code = response.status_code
            await _shielded_aclose(response)
            raise UpstreamRedirectError(status_code)
        if not _has_supported_content_encoding(response):
            await _shielded_aclose(response)
            raise OSError("upstream_unsupported_content_encoding")
        return response

    async def send_json(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
        """Send one upstream JSON request with egress pinning, no redirects, and bounded raw-byte read."""
        response = await self._dispatch(req, timeout, streaming=False)
        error_kind: str | None = None
        result: UpstreamResponse | None = None
        try:
            headers = {k.lower(): v for k, v in response.headers.items()}
            if 200 <= response.status_code < 300:
                body = await _read_stream_bytes(response, self._max_json_bytes, truncate=False)
            else:
                body = self._redact(await _read_stream_bytes(response, self._max_error_bytes, truncate=True))
            result = UpstreamResponse(status_code=response.status_code, headers=headers, body=body)
        except httpx.TimeoutException:
            error_kind = "timeout"
        except httpx.HTTPError:
            error_kind = "transport"
        finally:
            await _shielded_aclose(response)
        _raise_transport_error(error_kind)
        assert result is not None
        return result

    async def send_stream(self, req: ProviderRequest, timeout: float | None) -> UpstreamResponse:
        """Open an upstream streaming response without buffering successful SSE chunks."""
        response = await self._dispatch(req, timeout, streaming=True)
        headers = {k.lower(): v for k, v in response.headers.items()}
        if not 200 <= response.status_code < 300:
            error_kind: str | None = None
            body = b""
            try:
                body = self._redact(await _read_stream_bytes(response, self._max_error_bytes, truncate=True))
            except httpx.TimeoutException:
                error_kind = "timeout"
            except httpx.HTTPError:
                error_kind = "transport"
            finally:
                await _shielded_aclose(response)
            _raise_transport_error(error_kind)
            return UpstreamResponse(status_code=response.status_code, headers=headers, body=body)
        return UpstreamResponse(
            status_code=response.status_code,
            headers=headers,
            stream=_ManagedByteStream(response),
        )

    async def forward_request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes = b"",
        *,
        secret_ref_name: str | None = None,
        timeout: float | None = None,
    ) -> UpstreamResponse:
        """Forward an arbitrary HTTP request to an egress-validated upstream URL."""
        started = time.monotonic() if timeout is not None else None
        decision = await self._validate_egress(url, timeout=timeout)
        remaining_timeout = (timeout - (time.monotonic() - started)) if (timeout is not None and started is not None) else None
        effective_timeout = self._effective_timeout(remaining_timeout)
        out_headers: dict[str, str] = {}
        for raw_key, raw_value in headers.items():
            key, value = str(raw_key), str(raw_value)
            if not key or _contains_header_ctl(key) or _contains_header_ctl(value):
                raise ValueError("Header names and values must not contain CR, LF, or NUL bytes.")
            if key.lower() == "host":
                continue
            out_headers[key] = value
        if _header_value(out_headers, "accept-encoding") is None:
            out_headers["accept-encoding"] = "identity"
        if secret_ref_name and not _has_auth_header(out_headers):
            secret_val = await anyio.to_thread.run_sync(self.resolve_secret_by_name, secret_ref_name)
            if secret_val is not None:
                raw_secret = _validate_secret_header_value(secret_val.reveal())
                self._sent_secret.set(raw_secret)
                out_headers["authorization"] = f"Bearer {raw_secret}"
                if urlsplit(url).path.rstrip("/").endswith(("/messages", "/messages/count_tokens")):
                    out_headers["x-api-key"] = raw_secret
        client = await self._client_for(decision)
        request = client.build_request(
            method.upper(),
            decision.url,
            content=body,
            headers=out_headers,
            timeout=effective_timeout,
        )
        error_kind: str | None = None
        response: httpx.Response | None = None
        try:
            response = await client.send(request, stream=True, follow_redirects=False)
        except httpx.TimeoutException:
            error_kind = "timeout"
        except httpx.HTTPError:
            error_kind = "transport"
        _raise_transport_error(error_kind)
        assert response is not None
        try:
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            if 200 <= response.status_code < 300:
                resp_body = await _read_stream_bytes(response, self._max_json_bytes, truncate=False)
            else:
                resp_body = self._redact(await _read_stream_bytes(response, self._max_error_bytes, truncate=True))
            return UpstreamResponse(status_code=response.status_code, headers=resp_headers, body=resp_body)
        except httpx.TimeoutException:
            error_kind = "timeout"
        except httpx.HTTPError:
            error_kind = "transport"
        finally:
            await _shielded_aclose(response)
        _raise_transport_error(error_kind)
        raise AssertionError("unreachable")

    async def stream_candidate(
        self,
        candidate: CandidateSpec,
        dialect: str,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[bytes]:
        """Validate egress, inject brokered auth, classify non-2xx, and stream chunks immediately."""
        from .providers import PassthroughAdapter

        req = PassthroughAdapter().prepare_request(candidate, dialect, payload, secret=None)
        with self.candidate_scope("", candidate):
            response = await self.send_stream(req, timeout)
        if not 200 <= response.status_code < 300:
            failure = classify_http_failure(response.status_code, response.headers, response.body)
            raise UpstreamHttpError(failure)
        if response.stream is None:
            raise OSError("upstream_transport_error")
        try:
            async for chunk in response.stream:
                yield chunk
        finally:
            await response.stream.aclose()

    async def aclose(self) -> None:
        """Close all transport-owned httpx connection pools."""
        self._closed = True
        pools = list(self._pools.values())
        self._pools.clear()
        for client in pools:
            try:
                await _shielded_aclose(client)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def __aenter__(self) -> HttpxUpstreamTransport:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()
