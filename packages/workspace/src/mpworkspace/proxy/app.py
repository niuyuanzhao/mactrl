"""Sub-port proxy application factory and teardown."""

from __future__ import annotations

from collections.abc import Iterable
import logging
from typing import Any

import httpx
from tornado import routing, web

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.http_guard import _normalize_origin
from mpworkspace.auth import SessionAuth
from mpworkspace.config import WorkspaceConfig
from mpworkspace.proxy.a2a import A2ASessionManager
from mpworkspace.proxy.code_owner import CodeOwnerService
from mpworkspace.proxy.compression import SafeGZipContentEncoding
from mpworkspace.proxy.gate import trusted_origins as default_trusted_origins
from mpworkspace.proxy.handlers import (
    WS_MAX_MESSAGE_BYTES,
    ProxyContext,
    _CodeControlHandler,
    _HttpProxyHandler,
    _WsProxyHandler,
    _WsUpgradeMatcher,
)
from mpworkspace.proxy.headers import _explicit_port, frame_ancestors_policy
from mpworkspace.proxy.settings import (
    SubPortProxySpec,
    SubPortSettings,
    injection_rules,
    load_subport_settings,
    missing_secret_warnings,
)

CONNECT_TIMEOUT_S = 5.0
_LOG = logging.getLogger(__name__)


def _a2a_source(settings: SubPortSettings, password_ref: SecretRef | None) -> str:
    """Where the operator should check the a2a admin password (path or reference name, never a value)."""
    if settings.a2a_env_file is not None:
        return settings.a2a_env_file
    if password_ref is None:
        return ""
    return password_ref.name if password_ref.source == "env" else password_ref.location


def create_subport_proxy_app(
    config: WorkspaceConfig,
    spec: SubPortProxySpec,
    *,
    code_owner: CodeOwnerService | None = None,
    main_origin: str,
    auth: SessionAuth | None = None,
    http_client: httpx.AsyncClient | None = None,
    credential_broker: CredentialBroker | None = None,
    settings: SubPortSettings | None = None,
    workspace_port: int | None = None,
    serve_entrance: bool = False,
    a2a_sessions: A2ASessionManager | None = None,
    trusted_origins: Iterable[str] | None = None,
) -> web.Application:
    """Build a Tornado sub-port reverse proxy app enforcing SM06/SM19/SM21 boundaries.

    ``settings`` defaults to ``config.bundle_settings["control-panel"]["proxies"]``.
    ``workspace_port`` selects which configured origins are also framed under the other
    scheme and where unauthenticated navigations are sent to log in (default: the main
    origin's explicit port). ``serve_entrance`` marks a loopback-only listener behind a
    TLS-terminating serve front end. Pass the same ``a2a_sessions`` to sibling apps of one
    upstream so they share one admin session. ``trusted_origins`` defaults to
    ``mpworkspace.origins.allowed_origins(config)``. Missing server-held secrets are logged
    once per proxy (on the non-entrance app) with a warning naming each one.
    """
    canon_main = _normalize_origin(main_origin)
    if canon_main is None:
        raise ValueError("main_origin must be a valid http:// or https:// origin.")
    active_settings = settings if settings is not None else load_subport_settings(config)
    broker = credential_broker if credential_broker is not None else CredentialBroker()
    if not serve_entrance:
        for warning in missing_secret_warnings(spec.name, active_settings, broker):
            _LOG.warning("sub-port proxy %s: %s", spec.name, warning)
    owns_client = http_client is None
    timeout_s = active_settings.request_timeout_s
    client = (
        http_client
        if http_client is not None
        else httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(
            connect=CONNECT_TIMEOUT_S, read=timeout_s, write=timeout_s, pool=CONNECT_TIMEOUT_S))
    )
    active_code_owner = code_owner
    if spec.name == "code" and active_code_owner is None:
        active_code_owner = CodeOwnerService.for_config(config)
    username_ref, password_ref = active_settings.a2a_credential_refs()
    a2a = a2a_sessions
    if spec.name == "a2a" and a2a is None:
        a2a = A2ASessionManager(
            spec.upstream_url,
            broker,
            username_ref=username_ref,
            password_ref=password_ref,
            client=client,
        )
    origins = frozenset(trusted_origins) if trusted_origins is not None else default_trusted_origins(config)
    ctx = ProxyContext(
        spec=spec,
        settings=active_settings,
        rules=injection_rules(spec, active_settings),
        auth=auth if auth is not None else SessionAuth(config),
        broker=broker,
        client=client,
        frame_policy=frame_ancestors_policy(canon_main, origins, workspace_port=workspace_port),
        base_origins=origins | {canon_main},
        code_owner=active_code_owner if spec.name == "code" else None,
        a2a=a2a if spec.name == "a2a" else None,
        workspace_port=workspace_port if workspace_port is not None else _explicit_port(canon_main),
        log_mode=active_settings.proxy_log_mode(),
        a2a_source=_a2a_source(active_settings, password_ref) if spec.name == "a2a" else "",
    )
    rules: list[Any] = []
    if spec.name == "code":
        rules.append((r"/__ws/code/(claim|state|released|owner|evicted)/?", _CodeControlHandler))
    rules.append(routing.Rule(_WsUpgradeMatcher(), _WsProxyHandler))
    rules.append((r"/(.*)", _HttpProxyHandler))
    return web.Application(
        rules,
        subport=ctx,
        subport_spec=spec,
        subport_code_owner=ctx.code_owner,
        subport_http_client=client,
        subport_owns_client=owns_client,
        serve_entrance=serve_entrance,
        websocket_max_message_size=WS_MAX_MESSAGE_BYTES,
        transforms=[SafeGZipContentEncoding],
    )


async def close_subport_proxy_app(app: web.Application) -> None:
    """Close any owned outbound httpx client bound to a sub-port proxy application."""
    if app.settings.get("subport_owns_client"):
        client = app.settings.get("subport_http_client")
        if client is not None:
            await client.aclose()
