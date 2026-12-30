"""Browser origins the workspace trusts: configured, loopback, and this machine's tailnet identity.

Phones reach the workspace through ``tailscale serve`` at ``https://<tailnet-name>:<port>`` or
``https://<tailnet-name>`` (default 443), or directly over tailnet IPs. The tailnet identity comes
from ``tailscale status --json`` (``Self.DNSName`` and ``Self.TailscaleIPs``), never from a
request's Host header, so a forged Host cannot widen trust. Negative lookups expire quickly so a
boot-time race against Tailscale recovers without restarting the workspace.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import ipaddress
import json
import sys
import threading
import time
from typing import Any

from mpcore.http_guard import IngressPolicy
from mpcore.process import ProcessResult, run_argv
from mpworkspace.config import WorkspaceConfig
from mpworkspace.proxy.settings import all_subport_specs
from mpworkspace.serve_map import resolve_tailscale_bin
from mpworkspace.web_apps import WebAppsRegistry

RunnerFn = Callable[[Sequence[str]], ProcessResult]
_LOOKUP = object()
_POSITIVE_TTL_S = 300.0
_NEGATIVE_TTL_BASE_S = 5.0
_NEGATIVE_TTL_CAP_S = 300.0
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


@dataclass(frozen=True)
class TailnetIdentity:
    """Verified local Tailscale DNS name and active Tailnet IPs from ``tailscale status --json``."""

    dns_name: str | None = None
    tailscale_ips: tuple[str, ...] = ()


_EMPTY_IDENTITY = TailnetIdentity()
_cache_lock = threading.Lock()
_cached_identity: TailnetIdentity | None = None
_cached_until: float = 0.0
_consecutive_failures: int = 0
_logged_unavailable = False


def _clean_tailnet_ips(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    ips: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip().split("%", 1)[0]
        if not text:
            continue
        try:
            canon = str(ipaddress.ip_address(text))
        except ValueError:
            continue
        if canon not in seen:
            seen.add(canon)
            ips.append(canon)
    return tuple(ips)


def _format_host(host: str) -> str:
    stripped = host.strip()
    if ":" in stripped and not stripped.startswith("["):
        return f"[{stripped}]"
    return stripped


def tailnet_identity(
    *,
    tailscale_bin: str | None = None,
    runner: RunnerFn | None = None,
) -> TailnetIdentity:
    """Return this machine's tailnet DNS name and IPs, or an empty identity when unavailable."""
    binary = resolve_tailscale_bin(tailscale_bin)
    if binary is None:
        return _EMPTY_IDENTITY
    result = (runner or (lambda argv: run_argv(argv, timeout=10.0)))([binary, "status", "--json"])
    if result.timed_out or result.returncode != 0:
        return _EMPTY_IDENTITY
    try:
        self_info = json.loads(result.stdout or b"{}").get("Self") or {}
        if not isinstance(self_info, dict):
            return _EMPTY_IDENTITY
        raw_name = self_info.get("DNSName", "")
        ips = _clean_tailnet_ips(self_info.get("TailscaleIPs"))
    except (ValueError, AttributeError):
        return _EMPTY_IDENTITY
    name = str(raw_name or "").rstrip(".").lower() or None
    return TailnetIdentity(dns_name=name, tailscale_ips=ips)


def tailnet_dns_name(*, tailscale_bin: str | None = None, runner: RunnerFn | None = None) -> str | None:
    """Return this machine's tailnet DNS name (no trailing dot), or None when Tailscale is unavailable."""
    return tailnet_identity(tailscale_bin=tailscale_bin, runner=runner).dns_name


def reset_tailnet_cache() -> None:
    """Clear the cached Tailnet identity and failure backoff state (for isolated tests and re-probes)."""
    global _cached_identity, _cached_until, _consecutive_failures, _logged_unavailable
    with _cache_lock:
        _cached_identity = None
        _cached_until = 0.0
        _consecutive_failures = 0
        _logged_unavailable = False


def _negative_backoff_ttl(failures: int, *, base_s: float, cap_s: float) -> float:
    """Capped doubling backoff: base * 2**(failures - 1), capped at cap_s."""
    if base_s <= 0.0 or cap_s <= 0.0:
        return 0.0
    exponent = max(0, min(failures - 1, 30))
    return min(cap_s, base_s * (2 ** exponent))


def _cached_tailnet_identity(
    *,
    force: bool = False,
    clock: Callable[[], float] = time.monotonic,
    probe: Callable[[], TailnetIdentity] | None = None,
    positive_ttl_s: float = _POSITIVE_TTL_S,
    negative_ttl_s: float = _NEGATIVE_TTL_BASE_S,
    negative_ttl_cap_s: float = _NEGATIVE_TTL_CAP_S,
) -> TailnetIdentity:
    global _cached_identity, _cached_until, _consecutive_failures, _logged_unavailable
    now = clock()
    with _cache_lock:
        if not force and _cached_identity is not None and now < _cached_until:
            return _cached_identity
    identity = (probe or tailnet_identity)()
    has_dns = bool(identity.dns_name)
    now_after = clock()
    with _cache_lock:
        if has_dns:
            _consecutive_failures = 0
            ttl = max(0.0, positive_ttl_s)
            _logged_unavailable = False
        else:
            _consecutive_failures += 1
            ttl = _negative_backoff_ttl(
                _consecutive_failures,
                base_s=negative_ttl_s,
                cap_s=max(negative_ttl_s, negative_ttl_cap_s),
            )
            if not _logged_unavailable:
                _logged_unavailable = True
                sys.stderr.write("[workspace] tailnet name unavailable; will retry with backoff while serving\n")
        _cached_identity = identity
        _cached_until = now_after + ttl
        return identity


def cached_tailnet_identity() -> TailnetIdentity:
    """Return the cached local identity, probing when its TTL or retry backoff expires."""
    return _cached_tailnet_identity()


def _cached_tailnet_name() -> str | None:
    return cached_tailnet_identity().dns_name


_DEFAULT_CACHED_NAME = _cached_tailnet_name


def public_ports(config: WorkspaceConfig) -> list[int]:
    """Main port plus every sub-port proxy port, as published by the serve map."""
    if config.public_port is None:
        return []
    registry = WebAppsRegistry(config.resolved_web_apps_path(), base_port=config.public_port)
    specs = all_subport_specs(registry.to_subport_specs(config.public_port))
    return [config.public_port, *(config.public_port + spec.port_offset for spec in specs)]


def allowed_origins(
    config: WorkspaceConfig,
    *,
    dns_name: object = _LOOKUP,
    tailscale_ips: object = _LOOKUP,
    extra_hosts: Iterable[str] | None = None,
) -> frozenset[str]:
    """Union of configured origins, loopback origins (including [::1]), extra/LAN hosts, and tailnet DNS/IP origins."""
    ports = public_ports(config)
    origins = set(config.allowed_origins)
    for port in ports:
        for host in _LOOPBACK_HOSTS:
            origins.add(f"http://{host}:{port}")

    host_list = list(getattr(config, "extra_hosts", ()) or ())
    if extra_hosts is not None:
        host_list.extend(extra_hosts)
    for raw_host in host_list:
        if not isinstance(raw_host, str):
            continue
        cleaned = raw_host.strip().split("%", 1)[0]
        if not cleaned or cleaned in ("0.0.0.0", "::", "[::]"):
            continue
        formatted = _format_host(cleaned)
        for port in ports:
            origins.add(f"http://{formatted}:{port}")
            origins.add(f"https://{formatted}:{port}")

    resolved_name: str | None
    resolved_ips: tuple[str, ...]
    if dns_name is _LOOKUP and tailscale_ips is _LOOKUP:
        if _cached_tailnet_name is not _DEFAULT_CACHED_NAME:
            resolved_name = _cached_tailnet_name()
            resolved_ips = ()
        else:
            identity = _cached_tailnet_identity()
            resolved_name = identity.dns_name
            resolved_ips = identity.tailscale_ips
    else:
        if dns_name is _LOOKUP:
            resolved_name = _cached_tailnet_name()
        else:
            resolved_name = dns_name if isinstance(dns_name, str) and dns_name else None
        if tailscale_ips is _LOOKUP:
            if dns_name is None or _cached_tailnet_name is not _DEFAULT_CACHED_NAME:
                resolved_ips = ()
            else:
                resolved_ips = _cached_tailnet_identity().tailscale_ips
        elif tailscale_ips is None:
            resolved_ips = ()
        else:
            resolved_ips = _clean_tailnet_ips(list(tailscale_ips)) if isinstance(tailscale_ips, Iterable) else ()

    if isinstance(resolved_name, str) and resolved_name:
        clean_name = resolved_name.rstrip(".").lower()
        if clean_name:
            origins.add(f"https://{clean_name}")
            origins.update(f"https://{clean_name}:{port}" for port in ports)
    for ip_text in resolved_ips:
        formatted = _format_host(ip_text)
        origins.add(f"https://{formatted}")
        for port in ports:
            origins.add(f"https://{formatted}:{port}")
            origins.add(f"http://{formatted}:{port}")
    return frozenset(origins)


def refresh_server_origins(
    config: WorkspaceConfig,
    *,
    apps: Sequence[Any] = (),
    proxy_apps: Sequence[Any] = (),
    main_origin: str | None = None,
    bound_port: int | None = None,
    probe: Callable[[], TailnetIdentity] | None = None,
    clock: Callable[[], float] = time.monotonic,
    force: bool = True,
) -> bool:
    """Re-probe Tailnet identity off the event loop and update live ingress policies when origins grow."""
    from dataclasses import replace as dc_replace
    from mpworkspace.proxy.headers import frame_ancestors_policy

    identity = _cached_tailnet_identity(force=force, clock=clock, probe=probe)
    fresh = allowed_origins(config, dns_name=identity.dns_name, tailscale_ips=identity.tailscale_ips)
    if fresh <= config.allowed_origins:
        return False
    config.allowed_origins.update(fresh)
    updated_origins = frozenset(config.allowed_origins)
    policy = IngressPolicy(allowed_origins=updated_origins, allow_cross_site_navigation=True)
    for app in apps:
        app.settings["workspace_ingress"] = policy
    for proxy_app in proxy_apps:
        ctx = proxy_app.settings.get("subport")
        if ctx is None:
            continue
        new_base = ctx.base_origins | updated_origins
        origin_anchor = main_origin or next(iter(sorted(new_base)))
        ws_port = bound_port if bound_port is not None else ctx.workspace_port
        new_frame = frame_ancestors_policy(origin_anchor, new_base, workspace_port=ws_port)
        proxy_app.settings["subport"] = dc_replace(ctx, base_origins=new_base, frame_policy=new_frame)
    return True
