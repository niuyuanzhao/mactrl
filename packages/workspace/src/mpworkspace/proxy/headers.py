"""Request/response header policy for sub-port proxies: hop-by-hop, injection, frame-ancestors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.http_guard import _normalize_origin
from mpworkspace.auth import SESSION_COOKIE, SIGNOUT_COOKIE, strip_workspace_cookies
from mpworkspace.proxy.settings import HeaderInjection, SubPortProxySpec, SubPortSettings, injection_rules

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})
# Content-Encoding is forwarded verbatim: bodies are relayed raw, so the header must stay
# paired with the bytes if an upstream ignores the forced "Accept-Encoding: identity".
_STRIP_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "x-frame-options",
    "content-security-policy",
    "content-length",
})
_STRIP_REQUEST_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "host",
    "content-length",
    "accept-encoding",
    "cookie",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
    "sec-websocket-protocol",
})
# Client-identity headers a reverse proxy in front of the workspace may add; an upstream that
# gates management access on the peer address would otherwise treat every request as remote.
FORWARDED_IDENTITY_HEADERS = frozenset({
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "forwarded",
})
VALIDATOR_HEADERS = frozenset({"etag", "last-modified", "cache-control", "expires"})
INTEGRITY_HEADERS = frozenset({"accept-ranges", "content-digest", "digest", "content-md5"})

ResolvedSecrets = Mapping[SecretRef, SecretValue | None]


def _header_pairs(headers: Any) -> list[tuple[str, str]]:
    multi = getattr(headers, "multi_items", None)
    if callable(multi):
        return [(str(k), str(v)) for k, v in multi()]
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        return [(str(k), str(v)) for k, v in get_all()]
    return [(str(k), str(v)) for k, v in headers.items()]


def _connection_tokens(pairs: Iterable[tuple[str, str]]) -> frozenset[str]:
    """Collect header names nominated as hop-by-hop by every Connection header (RFC 9110 7.6.1)."""
    tokens: set[str] = set()
    for key, value in pairs:
        if key.lower() != "connection":
            continue
        for token in value.split(","):
            clean = token.strip().lower()
            if clean:
                tokens.add(clean)
    return frozenset(tokens)


def drop_headers(out: dict[str, str], names: Iterable[str]) -> None:
    """Remove every case variant of the given header names from a header dict in place."""
    lowered = {name.lower() for name in names}
    for key in [k for k in out if k.lower() in lowered]:
        out.pop(key)


def secrets_needed(rules: Iterable[HeaderInjection], path: str, *, websocket: bool) -> tuple[SecretRef, ...]:
    """Return the distinct SecretRefs whose rules apply to this request path."""
    refs: list[SecretRef] = []
    for rule in rules:
        if rule.secret_ref is not None and rule.applies(path, websocket=websocket) and rule.secret_ref not in refs:
            refs.append(rule.secret_ref)
    return tuple(refs)


def apply_injections(
    out: dict[str, str],
    rules: Iterable[HeaderInjection],
    path: str,
    *,
    websocket: bool,
    resolve: Callable[[SecretRef], SecretValue | None],
) -> None:
    """Strip client copies and inject resolved secret headers per rule, in place."""
    for rule in rules:
        matched = rule.applies(path, websocket=websocket)
        secret = resolve(rule.secret_ref) if matched and rule.secret_ref is not None else None
        if rule.strip_client == "always" or (rule.strip_client == "on_match" and matched) or secret is not None:
            drop_headers(out, (rule.header,))
        if secret is not None:
            out[rule.header] = f"{rule.value_prefix}{secret.reveal()}"


class CredentialUnavailableError(RuntimeError):
    """A configured SecretRef exists but could not be read safely (mode, symlink, I/O, format)."""

    def __init__(self, ref_name: str, cause: BaseException) -> None:
        super().__init__(f"Credential {ref_name!r} is unavailable ({type(cause).__name__}): {cause}")
        self.ref_name = ref_name


async def resolve_secrets(broker: CredentialBroker, refs: Iterable[SecretRef]) -> dict[SecretRef, SecretValue | None]:
    """Resolve SecretRefs off the event loop; absent secrets map to None, unreadable ones raise."""
    wanted = tuple(refs)
    if not wanted:
        return {}

    def work() -> dict[SecretRef, SecretValue | None]:
        out: dict[SecretRef, SecretValue | None] = {}
        for ref in wanted:
            try:
                out[ref] = broker.resolve(ref)
            except (OSError, ValueError) as exc:
                raise CredentialUnavailableError(ref.name, exc) from None
        return out

    return await asyncio.to_thread(work)


def _resolver(broker: CredentialBroker, resolved: ResolvedSecrets | None) -> Callable[[SecretRef], SecretValue | None]:
    def resolve(ref: SecretRef) -> SecretValue | None:
        if resolved is not None and ref in resolved:
            return resolved[ref]
        return broker.resolve(ref)

    return resolve


def _build_forwarded_headers(
    headers: Mapping[str, str],
    spec: SubPortProxySpec,
    broker: CredentialBroker,
    *,
    path: str = "/",
    rules: Iterable[HeaderInjection] | None = None,
    resolved: ResolvedSecrets | None = None,
    strip_forwarded: bool = False,
    keep_cookie: bool = False,
    strip_authorization: bool = False,
) -> dict[str, str]:
    """Build upstream HTTP request headers: drop hop-by-hop (and cookies unless kept), pin identity, inject."""
    pairs = _header_pairs(headers)
    strip = (_STRIP_REQUEST_HEADERS - {"cookie"} if keep_cookie else _STRIP_REQUEST_HEADERS) | _connection_tokens(pairs)
    if strip_forwarded:
        strip |= FORWARDED_IDENTITY_HEADERS
    if spec.strip_authorization or strip_authorization:
        strip |= {"authorization"}
    out: dict[str, str] = {}
    for key, value in pairs:
        lowered = key.lower()
        if lowered in strip or lowered.startswith("tailscale-user-"):
            continue
        if key.lower() == "cookie":
            value = strip_workspace_cookies(value)
            if not value:
                continue
        joiner = "; " if key.lower() == "cookie" else ", "
        out[key] = f"{out[key]}{joiner}{value}" if key in out else value
    # Pin identity so upstreams never compress: bodies are relayed raw and rewritten as text.
    out["Accept-Encoding"] = "identity"
    active = tuple(rules) if rules is not None else injection_rules(spec, SubPortSettings())
    apply_injections(out, active, path, websocket=False, resolve=_resolver(broker, resolved))
    return out


def build_ws_upstream_headers(
    rules: Iterable[HeaderInjection],
    broker: CredentialBroker,
    path: str,
    *,
    resolved: ResolvedSecrets | None = None,
    cookie: str | None = None,
) -> dict[str, str]:
    """Build upstream WebSocket headers from scratch: injected secrets plus an optional cookie.

    Browser headers (Origin included) are never relayed on upgrades; upstreams that compare
    Origin with Host would refuse a cross-port browser Origin.
    """
    out: dict[str, str] = {}
    if cookie:
        out["Cookie"] = cookie
    apply_injections(out, rules, path, websocket=True, resolve=_resolver(broker, resolved))
    return out


def _explicit_port(origin: str) -> int | None:
    netloc = urlsplit(origin).netloc
    host_end = netloc.rfind("]")
    tail = netloc[host_end + 1:] if host_end >= 0 else netloc
    if ":" not in tail:
        return None
    try:
        return int(tail.rsplit(":", 1)[1])
    except ValueError:
        return None


def frame_ancestors_policy(
    main_origin: str,
    allowed_origins: Iterable[str],
    *,
    workspace_port: int | None = None,
) -> str:
    """Return the CSP frame-ancestors directive for proxied responses.

    Lists ``'self'`` (same-origin nested frames such as code-server webviews), the main
    origin, and every configured origin. Origins whose explicit port is the workspace port
    are also listed under the other scheme, because a TLS-terminating front end makes an
    https parent embed a listener that sees plain http (CSP scheme upgrade is not applied
    uniformly by browsers). The Host header is never consulted.
    """
    canon_main = _normalize_origin(main_origin)
    if canon_main is None:
        raise ValueError("main_origin must be a valid http:// or https:// origin.")
    port = workspace_port if workspace_port is not None else _explicit_port(canon_main)
    ordered = [canon_main]
    for entry in sorted(allowed_origins):
        canon = _normalize_origin(entry)
        if canon is not None and canon not in ordered:
            ordered.append(canon)
    tokens: list[str] = ["'self'"]
    for canon in ordered:
        if canon not in tokens:
            tokens.append(canon)
        if port is not None and _explicit_port(canon) == port:
            scheme, rest = canon.split("://", 1)
            twin = f"{'https' if scheme == 'http' else 'http'}://{rest}"
            if twin not in tokens:
                tokens.append(twin)
    return "frame-ancestors " + " ".join(tokens)


def copy_response_headers(
    handler: Any,
    pairs: Iterable[tuple[str, str]],
    drop: frozenset[str] | set[str],
    *,
    skip: Callable[[str, str], bool] | None = None,
    mount_prefix: str = "",
    strip_prefix: bool = False,
    public_asset: bool = False,
) -> None:
    """Copy upstream headers while protecting Workspace cookies and path-mounted browser scopes."""
    seen: set[str] = set()
    for key, value in pairs:
        lowered = key.lower()
        if lowered in drop or (skip is not None and skip(lowered, value)):
            continue
        if lowered == "set-cookie" and (public_asset or value.split("=", 1)[0].strip().lower() in (SESSION_COOKIE, SIGNOUT_COOKIE)):
            continue
        if mount_prefix:
            if lowered == "service-worker-allowed":
                handler.set_header(key, mount_prefix + "/")
                continue
            if lowered == "location" and strip_prefix and value.startswith("/") and not value.startswith("//"):
                value = mount_prefix + value
        if lowered in seen:
            handler.add_header(key, value)
        else:
            handler.set_header(key, value)
            seen.add(lowered)
