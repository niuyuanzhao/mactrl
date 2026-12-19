"""Ingress gates for sub-port proxies: Fetch Metadata, embed-only, identity, listener origins."""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

from tornado import iostream

from mpcore.http_guard import IngressPolicy, _normalize_origin, check_fetch_metadata
from mpworkspace.proxy.settings import SubPortProxySpec

_EMBED_FRAME_DESTS = frozenset({"iframe", "frame"})
_HOSTNAME_RE = re.compile(r"[A-Za-z0-9.\-:]{1,253}")


def trusted_origins(config: Any) -> frozenset[str]:
    """Origins the sub-port gates accept: ``mpworkspace.origins.allowed_origins(config)``.

    Calls ``allowed_origins(config)`` whenever ``public_port`` is set (so tailnet and loopback
    serve-map origins are included); when ``public_port`` is None (ephemeral/test apps), skips
    the tailscale lookup and returns ``config.allowed_origins`` directly.
    """
    from mpworkspace.origins import allowed_origins  # local: mpworkspace.origins imports this package

    if getattr(config, "public_port", None) is None:
        return frozenset(allowed_origins(config, dns_name=None))
    return frozenset(allowed_origins(config))


def login_redirect_url(request: Any, *, workspace_port: int | None, serve_entrance: bool) -> str | None:
    """Return the main workspace login URL on the browser's host, or None when it cannot be formed.

    Legacy sub-ports redirected unauthenticated navigations to ``/login``; a proxy port has no
    login page of its own, so the redirect targets the workspace port on the same host.
    """
    if workspace_port is None:
        return None
    try:
        hostname = urlsplit("//" + (request.host or "")).hostname
    except ValueError:
        return None
    if not hostname or not _HOSTNAME_RE.fullmatch(hostname):
        return None
    scheme = "https" if serve_entrance or request.protocol == "https" else "http"
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{host_fmt}:{workspace_port}/login?next=%2F"


def _is_loopback_ip(remote_ip: str | None) -> bool:
    if not remote_ip:
        return False
    try:
        addr = ipaddress.ip_address(remote_ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _listener_origins(request: Any) -> frozenset[str]:
    """Derive this listener's own origins from the accepted socket, never from the Host header."""
    stream = getattr(getattr(request, "connection", None), "stream", None)
    sock = getattr(stream, "socket", None)
    if sock is None:
        return frozenset()
    try:
        sockname = sock.getsockname()
    except OSError:
        return frozenset()
    if not isinstance(sockname, tuple) or len(sockname) < 2:
        return frozenset()
    host = str(sockname[0]).split("%", 1)[0]
    try:
        port = int(sockname[1])
    except (TypeError, ValueError):
        return frozenset()
    scheme = "https" if isinstance(stream, iostream.SSLIOStream) else "http"
    hosts = [host]
    if _is_loopback_ip(host):
        hosts.extend(("127.0.0.1", "localhost", "::1"))
    origins: set[str] = set()
    for item in hosts:
        host_fmt = f"[{item}]" if ":" in item else item
        canon = _normalize_origin(f"{scheme}://{host_fmt}:{port}")
        if canon is not None:
            origins.add(canon)
    return frozenset(origins)


def _host_allowed(host: str, scheme: str, policy: IngressPolicy, *, serve_entrance: bool) -> bool:
    """Compare the request authority to the configured and socket-derived origins."""
    if not host or any(char.isspace() for char in host):
        return False
    allowed = {_normalize_origin(value) for value in policy.allowed_origins}
    schemes = (scheme, "https") if serve_entrance else (scheme,)
    return any((candidate := _normalize_origin(f"{kind}://{host}")) is not None and candidate in allowed
               for kind in schemes)


def _check_embed_only(site: str, mode: str, dest: str) -> tuple[bool, int, str] | None:
    """Admit iframe navigations, same-origin subresources, and clients without Fetch Metadata."""
    if not site and not mode and not dest:
        return None
    if site and site not in ("same-origin", "same-site"):
        return False, 403, f"embed_only proxy refuses Sec-Fetch-Site={site}"
    if dest in _EMBED_FRAME_DESTS:
        return None
    if mode == "navigate" or dest == "document":
        return False, 403, "embed_only proxy refuses top-level navigation"
    if site == "same-site":
        # Same-site non-frame requests come from the embedding page itself, not the iframe.
        return False, 403, "embed_only proxy requires iframe destination"
    return None


def _check_subport_fetch_metadata(
    method: str,
    headers: Mapping[str, str],
    *,
    spec: SubPortProxySpec,
    policy: IngressPolicy,
) -> tuple[bool, int, str]:
    upper = method.strip().upper()
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    mode = (headers.get("Sec-Fetch-Mode") or "").strip().lower()
    dest = (headers.get("Sec-Fetch-Dest") or "").strip().lower()

    if spec.embed_only:
        verdict = _check_embed_only(site, mode, dest)
        if verdict is not None:
            return verdict

    # Allow same-site GET/HEAD navigate embedding from the main workspace into the sub-port iframe.
    if site == "same-site" and upper in ("GET", "HEAD") and mode == "navigate":
        origin_raw = headers.get("Origin")
        if origin_raw is not None:
            canon = _normalize_origin(origin_raw)
            allowed = {o for o in (_normalize_origin(x) for x in policy.allowed_origins) if o is not None}
            if canon is None or (allowed and canon not in allowed):
                return False, 403, "Origin not in allowlist"
        return True, 200, "same-site navigate embedding"

    # A browser that sends an allowlisted Origin without Sec-Fetch-Site (older Safari / WebKit)
    # passes just as on the main port (BaseHandler._check_ingress); foreign/opaque Origin is 403.
    if not site and headers.get("Origin") is not None:
        from mpcore.http_guard import check_ws_origin

        try:
            decision = check_ws_origin(headers, policy.allowed_origins)
        except ValueError:
            return False, 403, "invalid_origin"
        return decision.allowed, decision.status_code, decision.reason

    # Non-browser clients (no Fetch Metadata, no Origin) pass on every method, as on the main
    # port and the legacy sub-ports; identity is still required afterwards.
    decision = check_fetch_metadata(
        method,
        headers,
        is_navigation=(upper in ("GET", "HEAD") and mode == "navigate"),
        allow_missing_non_browser=True,
        policy=policy,
    )
    return decision.allowed, decision.status_code, decision.reason


def _subport_identity(handler: Any, auth: Any) -> bool:
    """Resolve identity through the workspace SessionAuth (serve entrance, loopback, cookie)."""
    return bool(auth.authenticate(handler))
