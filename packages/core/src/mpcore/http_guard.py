"""HTTP ingress guards, redirect validation, egress SSRF validation, and config endpoint adapter."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mpcore.resource import CasConflictError, ManifestError, ResourceError, ResourceStore

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_SAFE_NAV_METHODS = frozenset({"GET", "HEAD"})
_MAX_UNQUOTE_DEPTH = 10

ResolverFn = Callable[[str], Iterable[str]]


class IngressPolicy(BaseModel):
    """Explicit origin allowlist and navigation rules for HTTP ingress checks."""

    model_config = ConfigDict(frozen=True)

    allowed_origins: frozenset[str] = Field(default_factory=frozenset)
    allow_cross_site_navigation: bool = True


class GuardDecision(BaseModel):
    """Admission decision returned by HTTP and WebSocket security gates."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    status_code: int
    reason: str


class EgressPolicy(BaseModel):
    """Policy governing outbound URL targets."""

    model_config = ConfigDict(frozen=True)

    allow_private: bool = False
    allowed_hosts: frozenset[str] = Field(default_factory=frozenset)
    allowed_schemes: frozenset[str] = Field(default_factory=lambda: frozenset({"http", "https"}))


class EgressDecision(BaseModel):
    """Validated egress admission result carrying pinned resolved IPs for transport dialing."""

    model_config = ConfigDict(frozen=True)

    allowed: bool
    reason: str
    url: str = ""
    scheme: str = ""
    hostname: str = ""
    port: int | None = None
    resolved_ips: tuple[str, ...] = ()


def _header_get(headers: Mapping[str, str], name: str) -> str | None:
    needle = name.lower()
    for key, value in headers.items():
        if key.lower() == needle:
            return value
    return None


def is_loopback_host_header(host: str | None) -> bool:
    """Accept localhost, 127.0.0.1 or [::1] with an optional numeric port (1–65535)."""
    if host is None:
        return False
    raw = host.strip(" \t")
    if not raw or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    if raw.startswith("["):
        name, close, rest = raw[1:].partition("]")
        if not close or name != "::1" or (rest and not rest.startswith(":")):
            return False
        port = rest[1:] if rest else None
    else:
        name, sep, port_part = raw.partition(":")
        if name.lower() not in ("127.0.0.1", "localhost"):
            return False
        port = port_part if sep else None
    return port is None or (re.fullmatch(r"[0-9]{1,5}", port) is not None and 1 <= int(port) <= 65535)


def _normalize_origin(origin: str) -> str | None:
    if not isinstance(origin, str):
        return None
    raw = origin.strip()
    if not raw or raw.lower() == "null":
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    if parts.path or parts.query or parts.fragment:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if not host:
        return None
    scheme = parts.scheme.lower()
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host.lower()
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host_fmt}"
    return f"{scheme}://{host_fmt}:{port}"


def _canonical_allowlist(allowed_origins: Iterable[str]) -> tuple[set[str], bool]:
    normalized: set[str] = set()
    had_entries = False
    for entry in allowed_origins:
        had_entries = True
        canon = _normalize_origin(entry)
        if canon is not None:
            normalized.add(canon)
    return normalized, had_entries


def _origin_matches_host(origin_canon: str, host_header: str | None) -> bool:
    if not host_header or "/" in host_header or "@" in host_header or " " in host_header:
        return False
    try:
        origin_parts = urlsplit(origin_canon)
    except ValueError:
        return False
    candidate = _normalize_origin(f"{origin_parts.scheme}://{host_header.strip()}")
    return candidate is not None and candidate == origin_canon


def check_fetch_metadata(
    method: str,
    headers: Mapping[str, str],
    *,
    is_navigation: bool = False,
    allow_missing_non_browser: bool = False,
    policy: IngressPolicy | None = None,
) -> GuardDecision:
    """Enforce Fetch Metadata (Sec-Fetch-Site) and Origin checks before auth or body reads."""
    upper_method = method.strip().upper()
    if not upper_method:
        return GuardDecision(allowed=False, status_code=400, reason="missing HTTP method")

    cfg = policy if policy is not None else IngressPolicy()
    allowed_set, has_explicit_allowlist = _canonical_allowlist(cfg.allowed_origins)
    if has_explicit_allowlist and not allowed_set:
        return GuardDecision(allowed=False, status_code=403, reason="invalid_allowed_origins")

    origin_raw = _header_get(headers, "Origin")
    if origin_raw is not None:
        origin_canon = _normalize_origin(origin_raw)
        if origin_canon is None:
            return GuardDecision(allowed=False, status_code=403, reason="invalid_origin")
        if has_explicit_allowlist:
            if origin_canon not in allowed_set:
                return GuardDecision(allowed=False, status_code=403, reason="Origin not in allowlist")
        else:
            host_header = _header_get(headers, "Host")
            if not _origin_matches_host(origin_canon, host_header):
                return GuardDecision(allowed=False, status_code=403, reason="Origin does not match Host")

    site_raw = _header_get(headers, "Sec-Fetch-Site")
    mode_raw = _header_get(headers, "Sec-Fetch-Mode")
    dest_raw = _header_get(headers, "Sec-Fetch-Dest")

    if site_raw is None or not site_raw.strip():
        if upper_method in _SAFE_METHODS:
            if allow_missing_non_browser or is_navigation:
                return GuardDecision(allowed=True, status_code=200, reason="safe request without Fetch Metadata")
            return GuardDecision(allowed=False, status_code=403, reason="missing Sec-Fetch-Site")
        if allow_missing_non_browser and origin_raw is None:
            return GuardDecision(allowed=True, status_code=200, reason="explicit non-browser opt-in")
        return GuardDecision(allowed=False, status_code=403, reason="missing Sec-Fetch-Site for mutating request")

    site = site_raw.strip().lower()
    if site in ("same-origin", "none"):
        return GuardDecision(allowed=True, status_code=200, reason=f"Sec-Fetch-Site={site}")

    if site in ("cross-site", "same-site"):
        if is_navigation and cfg.allow_cross_site_navigation and upper_method in _SAFE_NAV_METHODS:
            mode = (mode_raw or "").strip().lower()
            dest = (dest_raw or "").strip().lower()
            if mode == "navigate" and dest == "document":
                return GuardDecision(allowed=True, status_code=200, reason="safe top-level navigation")
        return GuardDecision(allowed=False, status_code=403, reason=f"blocked Sec-Fetch-Site={site}")

    return GuardDecision(allowed=False, status_code=403, reason=f"unknown Sec-Fetch-Site={site}")


def check_ws_origin(
    headers: Mapping[str, str],
    allowed_origins: set[str] | frozenset[str],
) -> GuardDecision:
    """Require an explicit, non-opaque, allowlisted Origin on every WebSocket upgrade."""
    origin_raw = _header_get(headers, "Origin")
    if origin_raw is None or not origin_raw.strip():
        return GuardDecision(allowed=False, status_code=403, reason="missing WebSocket Origin")
    origin_canon = _normalize_origin(origin_raw)
    if origin_canon is None:
        return GuardDecision(allowed=False, status_code=403, reason="invalid_origin")
    allowed_set, _ = _canonical_allowlist(allowed_origins)
    if origin_canon not in allowed_set:
        return GuardDecision(allowed=False, status_code=403, reason="WebSocket Origin not in allowlist")
    return GuardDecision(allowed=True, status_code=200, reason="allowlisted WebSocket Origin")


def _is_safe_relative_url(candidate: str) -> bool:
    if not candidate:
        return False
    current = candidate
    for _ in range(_MAX_UNQUOTE_DEPTH):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in current):
            return False
        if "\\" in current:
            return False
        if not current.startswith("/") or current.startswith("//"):
            return False
        try:
            parts = urlsplit(current)
        except ValueError:
            return False
        if parts.scheme or parts.netloc:
            return False
        if parts.path.startswith("//") or "\\" in parts.path:
            return False
        decoded = unquote(current)
        if decoded == current:
            return True
        current = decoded
    return False


def check_safe_next_url(next_url: str | None, *, default: str = "/") -> str:
    """Return a safe relative redirect target or fall back to a validated default."""
    safe_default = default if _is_safe_relative_url(default) else "/"
    if not isinstance(next_url, str):
        return safe_default
    if _is_safe_relative_url(next_url):
        return next_url
    return safe_default


def _ip_is_blocked(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _ip_is_blocked(addr.ipv4_mapped)
        if addr.is_site_local:
            return "site-local address"
    if addr.is_loopback:
        return "loopback address"
    if addr.is_private:
        return "private address"
    if addr.is_link_local:
        return "link-local address"
    if addr.is_multicast:
        return "multicast address"
    if addr.is_reserved:
        return "reserved address"
    if addr.is_unspecified:
        return "unspecified address"
    if not addr.is_global:
        return "non-global address"
    return None


def _default_dns_resolver(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos if info[4]]


def resolve_egress_url(
    url: str,
    *,
    policy: EgressPolicy | None = None,
    resolver: ResolverFn | None = None,
    resolve_dns: bool = True,
) -> EgressDecision:
    """Validate an outbound URL and return its pinned validated IP addresses."""
    if not isinstance(url, str) or not url.strip():
        return EgressDecision(allowed=False, reason="invalid_url")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return EgressDecision(allowed=False, reason="invalid_url")

    clean_url = url.strip()
    cfg = policy if policy is not None else EgressPolicy()
    try:
        parts = urlsplit(clean_url)
        host = parts.hostname
        explicit_port = parts.port
    except ValueError:
        return EgressDecision(allowed=False, reason="invalid_url")

    scheme = parts.scheme.lower()
    allowed_schemes = {s.lower() for s in cfg.allowed_schemes}
    if scheme not in allowed_schemes:
        return EgressDecision(allowed=False, reason=f"disallowed scheme: {scheme or 'none'}")
    if parts.username is not None or parts.password is not None:
        return EgressDecision(allowed=False, reason="credentials in URL are not allowed")

    if not host:
        return EgressDecision(allowed=False, reason="invalid_url")
    host_norm = host.rstrip(".").lower()
    if not host_norm:
        return EgressDecision(allowed=False, reason="invalid_url")

    port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80 if scheme == "http" else None)

    if cfg.allowed_hosts:
        allowed_hosts = {h.rstrip(".").lower() for h in cfg.allowed_hosts}
        if host_norm not in allowed_hosts:
            return EgressDecision(allowed=False, reason=f"host not in allowlist: {host_norm}")

    literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        literal_ip = ipaddress.ip_address(host_norm.split("%", 1)[0])
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not cfg.allow_private:
            reason = _ip_is_blocked(literal_ip)
            if reason is not None:
                return EgressDecision(allowed=False, reason=f"blocked {reason}: {literal_ip}")
        return EgressDecision(
            allowed=True,
            reason="ok",
            url=clean_url,
            scheme=scheme,
            hostname=host_norm,
            port=port,
            resolved_ips=(str(literal_ip),),
        )

    if not cfg.allow_private and (
        host_norm in ("localhost", "localhost.localdomain") or host_norm.endswith(".localhost")
    ):
        return EgressDecision(allowed=False, reason=f"blocked loopback hostname: {host_norm}")

    active_resolver: ResolverFn | None = resolver
    if active_resolver is None and resolve_dns:
        active_resolver = _default_dns_resolver

    validated_ips: list[str] = []
    if active_resolver is not None:
        try:
            resolved_raw = list(active_resolver(host_norm))
        except Exception:
            return EgressDecision(allowed=False, reason="DNS resolution failed")
        if not resolved_raw:
            return EgressDecision(allowed=False, reason="DNS resolution returned no addresses")
        for ip_text in resolved_raw:
            try:
                addr = ipaddress.ip_address(str(ip_text).split("%", 1)[0])
            except ValueError:
                return EgressDecision(allowed=False, reason="invalid resolved IP address")
            if not cfg.allow_private:
                reason = _ip_is_blocked(addr)
                if reason is not None:
                    return EgressDecision(allowed=False, reason=f"resolved {reason}: {addr}")
            canonical = str(addr)
            if canonical not in validated_ips:
                validated_ips.append(canonical)

    return EgressDecision(
        allowed=True,
        reason="ok",
        url=clean_url,
        scheme=scheme,
        hostname=host_norm,
        port=port,
        resolved_ips=tuple(validated_ips),
    )


def validate_egress_url(
    url: str,
    *,
    policy: EgressPolicy | None = None,
    resolver: ResolverFn | None = None,
    resolve_dns: bool = True,
) -> tuple[bool, str]:
    """Validate an outbound URL against scheme, host allowlist, literal IP, and DNS IP rules."""
    decision = resolve_egress_url(url, policy=policy, resolver=resolver, resolve_dns=resolve_dns)
    return decision.allowed, decision.reason


def create_pinned_transport(
    decision: EgressDecision,
    *,
    verify: Any = True,
    backend_factory: Callable[[], Any] | None = None,
) -> Any:
    """Build an httpx transport that dials only decision.resolved_ips while preserving Host and SNI."""
    if not decision.allowed or not decision.resolved_ips or not decision.hostname or decision.port is None:
        raise ValueError("EgressDecision must be allowed and carry hostname, port, and validated resolved_ips.")
    import httpcore
    import httpx
    from httpx._transports.default import ResponseStream, map_httpcore_exceptions

    base_backend = backend_factory() if backend_factory is not None else httpcore.SyncBackend()

    class _PinnedBackend(httpcore.NetworkBackend):
        def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> Any:
            if host.rstrip(".").lower() != decision.hostname or port != decision.port:
                raise httpcore.ConnectError("Pinned egress transport refused unapproved host or port.")
            last_exc: Exception | None = None
            for ip in decision.resolved_ips:
                try:
                    return base_backend.connect_tcp(
                        ip,
                        port,
                        timeout=timeout,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                except Exception as exc:  # pragma: no cover - multi-IP fallback
                    last_exc = exc
            raise last_exc if last_exc is not None else httpcore.ConnectError("No pinned IP accepted connection.")

        def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options: Any = None) -> Any:
            raise httpcore.ConnectError("Unix sockets are disallowed by pinned egress transport.")

        def sleep(self, seconds: float) -> None:
            base_backend.sleep(seconds)

    ssl_context = httpx.create_ssl_context(verify=verify, trust_env=False)
    pool = httpcore.ConnectionPool(ssl_context=ssl_context, network_backend=_PinnedBackend())

    class _PinnedTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            req_host = (request.url.host or "").rstrip(".").lower()
            req_port = request.url.port or (443 if request.url.scheme == "https" else 80 if request.url.scheme == "http" else None)
            if request.url.scheme.lower() != decision.scheme or req_host != decision.hostname or req_port != decision.port:
                raise httpx.ConnectError("Pinned egress transport refused mismatched request target.")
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
                resp = pool.handle_request(req)
            return httpx.Response(
                status_code=resp.status,
                headers=resp.headers,
                stream=ResponseStream(resp.stream),
                extensions=resp.extensions,
            )

        def close(self) -> None:
            pool.close()

    return _PinnedTransport()


def error_envelope(
    status: int,
    code: str,
    message: str,
    *,
    details: Any = None,
) -> dict[str, Any]:
    """Build a standard API error envelope without leaking internal secrets."""
    payload: dict[str, Any] = {
        "error": {
            "status": int(status),
            "code": str(code),
            "message": str(message),
        }
    }
    if details is not None:
        payload["error"]["details"] = details
    return payload


def _serialize_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value


def _sanitize_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        err_type = str(err.get("type", "validation_error"))
        loc = [part if isinstance(part, (str, int)) else str(part) for part in err.get("loc", ())]
        if err_type in ("value_error", "assertion_error"):
            safe_msg = "invalid field value"
        else:
            safe_msg = str(err.get("msg", "invalid field value"))
        sanitized.append({"loc": loc, "type": err_type, "message": safe_msg})
    return sanitized


def _extract_validation_error(exc: BaseException) -> ValidationError | None:
    if isinstance(exc, ValidationError):
        return exc
    if isinstance(exc.__cause__, ValidationError):
        return exc.__cause__
    if isinstance(exc.__context__, ValidationError):
        return exc.__context__
    return None


class ConfigEndpointAdapter:
    """Framework-agnostic GET/POST CAS adapter backed by a ResourceStore."""

    def __init__(self, store: ResourceStore) -> None:
        self._store = store

    def handle_get(
        self,
        live_probe: Callable[[], Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        try:
            revision = self._store.read()
        except ManifestError as exc:
            val_err = _extract_validation_error(exc)
            if val_err is not None:
                return 500, error_envelope(
                    500,
                    "validation_error",
                    "stored config failed validation",
                    details=_sanitize_validation_errors(val_err),
                )
            return 500, error_envelope(500, "manifest_error", "stored config could not be loaded")
        except ValidationError as exc:
            return 500, error_envelope(
                500,
                "validation_error",
                "stored config failed validation",
                details=_sanitize_validation_errors(exc),
            )

        body: dict[str, Any] = {
            "rev": revision.rev,
            "digest": revision.digest,
            "status": revision.status,
            "value": _serialize_value(revision.value),
        }
        if revision.error is not None:
            body["error"] = "stored config degraded"

        if live_probe is not None:
            try:
                live_data = live_probe()
            except Exception as exc:
                body["live"] = {"status": "degraded", "error": str(exc)}
            else:
                body["live"] = {"status": "ok", "data": _serialize_value(live_data)}

        return 200, body

    def handle_post(
        self,
        body: Mapping[str, Any],
        *,
        merge_mode: str = "replace",
        post_verify: Callable[[Any], None] | None = None,
        allow_unconditional: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(body, Mapping):
            return 400, error_envelope(400, "invalid_body", "request body must be a JSON object")
        if "value" not in body:
            return 400, error_envelope(400, "missing_value", "request body must include 'value'")

        if "expected_rev" not in body:
            if not allow_unconditional:
                return 400, error_envelope(
                    400,
                    "missing_expected_rev",
                    "request body must include string 'expected_rev'",
                )
            expected_rev: str | None = None
        else:
            raw_expected = body["expected_rev"]
            if isinstance(raw_expected, str):
                expected_rev = raw_expected
            elif raw_expected is None and allow_unconditional:
                expected_rev = None
            else:
                return 400, error_envelope(
                    400,
                    "invalid_expected_rev",
                    "expected_rev must be a string",
                )

        candidate = body["value"]
        try:
            committed = self._store.save(
                candidate,
                expected_rev=expected_rev,
                merge_mode=merge_mode,
                post_verify=post_verify,
            )
        except CasConflictError as exc:
            return 409, error_envelope(
                409,
                "cas_conflict",
                "configuration revision conflict",
                details={
                    "current_rev": exc.current_rev,
                    "current_value": _serialize_value(exc.current_value),
                },
            )
        except ValidationError as exc:
            return 400, error_envelope(
                400,
                "validation_error",
                "invalid configuration payload",
                details=_sanitize_validation_errors(exc),
            )
        except (ManifestError, ResourceError, ValueError, TypeError) as exc:
            val_err = _extract_validation_error(exc)
            if val_err is not None:
                return 400, error_envelope(
                    400,
                    "validation_error",
                    "invalid configuration payload",
                    details=_sanitize_validation_errors(val_err),
                )
            return 400, error_envelope(400, "invalid_config", "invalid configuration payload")

        return 200, {
            "rev": committed.rev,
            "digest": committed.digest,
            "status": committed.status,
            "value": _serialize_value(committed.value),
        }
