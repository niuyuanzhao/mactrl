"""Declarative sub-port proxy specs, operator settings, and the header-injection rule table."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
import posixpath
import re
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.credentials import SecretRef
from mpworkspace.proxy.admin_session import AISTUDIO_ADMIN, GEMINI_WEB_ADMIN, WebAdminProfile

CPA_ADMIN_PREFIX = "/v0/management"
CPA_V8_ADMIN_PREFIX = "/v8/management"
BIFROST_ADMIN_PREFIX = "/api"
BIFROST_TOKEN_HEADER = "X-Bifrost-Setup-Token"
PROXY_LOG_ENV = "WORKSPACE_PROXY_LOG"
_SETTINGS_BUNDLE = "control-panel"
_SETTINGS_KEY = "proxies"


class SubPortProxySpec(BaseModel):
    """Declarative specification for one workspace-managed sub-port reverse proxy."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=48)
    port_offset: int = Field(ge=1, le=65535)
    upstream_url: str = Field(min_length=1)
    embed_only: bool = False
    serve_offset: int = Field(default=3, ge=1, le=65535)
    admin_profile: WebAdminProfile | None = None
    admin_label: str = ""
    transient: bool = False
    header_inject_secret_ref: SecretRef | None = None
    header_inject_name: str = "Authorization"
    header_inject_prefix: str = "Bearer "
    mount_prefix: str = ""
    strip_prefix: bool = False
    public_assets: tuple[str, ...] = ()
    strip_authorization: bool = False
    stream_max_seconds: float | None = None
    loopback_only: bool = False
    forward_cookies: bool = True

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        clean = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,48}", clean):
            raise ValueError("SubPortProxySpec.name must match [a-z0-9_-]{1,48}.")
        return clean

    @field_validator("upstream_url")
    @classmethod
    def _validate_upstream_url(cls, value: str) -> str:
        clean = value.strip()
        parts = urlsplit(clean)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc or not parts.hostname:
            raise ValueError("upstream_url must be a valid http:// or https:// URL.")
        return clean.rstrip("/")


def default_subport_specs(
    upstream_overrides: Mapping[str, str] | None = None,
) -> tuple[SubPortProxySpec, ...]:
    """Return canonical sub-port reverse proxy specs with verified port and serve offsets.

    Port offsets match the browser's ``proxyBase(offset)`` arithmetic. Serve offsets
    give each TLS mapping a separate loopback listener without port collisions.
    """
    overrides = {k.strip().lower(): v for k, v in (upstream_overrides or {}).items()}
    return tuple(
        SubPortProxySpec(
            name=name, port_offset=offset, upstream_url=overrides.get(name, url), serve_offset=serve,
            **options,
        )
        for name, offset, url, serve, options in (
            ("bifrost", 1, "http://127.0.0.1:19000", 4, {}),
            ("cpa", 2, "http://127.0.0.1:8317", 5, {"embed_only": True}),
            ("code", 6, "http://127.0.0.1:19100", 9, {}),
            ("a2a", 7, "http://127.0.0.1:2048", 10,
             {"embed_only": True, "admin_profile": AISTUDIO_ADMIN, "admin_label": "AI Studio"}),
            ("gw", 8, "http://127.0.0.1:8007", 11,
             {"embed_only": True, "admin_profile": GEMINI_WEB_ADMIN, "admin_label": "Gemini Web"}),
            ("gwlogin", 12, "http://127.0.0.1:12048", 13,
             {"embed_only": True, "admin_profile": AISTUDIO_ADMIN, "admin_label": "Gemini Web login helper",
              "transient": True}),
        )
    )


def all_subport_specs(
    extra_specs: Sequence[SubPortProxySpec] = (), upstream_overrides: Mapping[str, str] | None = None,
) -> tuple[SubPortProxySpec, ...]:
    """Merge built-ins and declarative proxies with unique names and nonoverlapping listener offsets."""
    from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET

    specs = default_subport_specs(upstream_overrides) + tuple(extra_specs)
    names = {"workspace"}
    offsets = {0, DEFAULT_SERVE_OFFSET}
    for spec in specs:
        if spec.name in names:
            raise ValueError(f"Duplicate proxy name {spec.name!r}.")
        names.add(spec.name)
        for offset in (spec.port_offset, spec.serve_offset):
            if offset in offsets:
                raise ValueError(f"Proxy {spec.name!r} reuses listener offset {offset}.")
            offsets.add(offset)
    return specs


class AdminSessionCredentials(BaseModel):
    """Optional credential references for an upstream admin session."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    username: SecretRef | None = None
    password: SecretRef | None = None


class SubPortSettings(BaseModel):
    """Operator settings for ``bundle_settings["control-panel"]["proxies"]``.

    Credentials are SecretRef declarations resolved at runtime. Admin event streams use
    a separate lifetime cap instead of the regular request timeout.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    cpa_management_key: SecretRef | None = None
    cpa_auto_login: bool = True
    bifrost_setup_token: SecretRef | None = None
    admin_sessions: Mapping[str, AdminSessionCredentials] = Field(default_factory=dict)
    admin_stream_max_seconds: float = Field(default=300.0, gt=0, le=3600, allow_inf_nan=False)
    request_timeout_s: float = Field(default=60.0, gt=0, le=3600, allow_inf_nan=False)
    proxy_log: Literal["off", "key", "all"] | None = None
    legacy_code_owner_file: str | None = Field(default=None, min_length=1)

    @field_validator("admin_sessions")
    @classmethod
    def _validate_admin_sessions(cls, value: Mapping[str, AdminSessionCredentials]) -> Mapping[str, AdminSessionCredentials]:
        allowed = {spec.name for spec in default_subport_specs() if spec.admin_profile is not None}
        if value.keys() - allowed:
            raise ValueError("admin_sessions keys must name configured admin proxies: " + ", ".join(sorted(allowed)))
        return value

    def admin_credential_refs(self, name: str) -> tuple[SecretRef | None, SecretRef | None]:
        """Return the named proxy's username/password references, without reading them."""
        credentials = self.admin_sessions.get(name)
        return (credentials.username, credentials.password) if credentials else (None, None)

    def proxy_log_mode(self, env: Mapping[str, str] | None = None) -> str:
        """Return the diagnostics mode: the setting, else ``WORKSPACE_PROXY_LOG`` (unset=off, all, other=key)."""
        if self.proxy_log is not None:
            return self.proxy_log
        raw = (os.environ if env is None else env).get(PROXY_LOG_ENV, "").strip()
        if not raw:
            return "off"
        return "all" if raw == "all" else "key"


def missing_secret_warnings(spec: SubPortProxySpec, settings: SubPortSettings, broker: Any) -> tuple[str, ...]:
    """Describe each server-held secret this proxy needs that is undeclared, absent, or unreadable."""
    spec_name = spec.name
    wanted: list[tuple[str, SecretRef | None, str]] = []
    if spec_name == "cpa":
        wanted.append(("CPA management key", settings.cpa_management_key, "cpa_management_key"))
    elif spec_name == "bifrost":
        wanted.append(("Bifrost setup token", settings.bifrost_setup_token, "bifrost_setup_token"))
    elif spec.admin_profile is not None and not spec.transient:
        wanted.append((f"{spec.admin_label or spec_name} admin password", settings.admin_credential_refs(spec_name)[1],
                       f"admin_sessions.{spec_name}.password"))
    out: list[str] = []
    for label, ref, key in wanted:
        if ref is None:
            out.append(f"{label} is not configured (proxies.{key}); the {spec_name} panel will not be logged in.")
            continue
        try:
            value = broker.resolve(ref)
        except (OSError, ValueError) as exc:
            out.append(f"{label} ({ref.name}) is unreadable ({type(exc).__name__}); requests needing it fail with 503.")
            continue
        if value is None:
            out.append(f"{label} ({ref.name}) is absent or empty; the {spec_name} panel will not be logged in.")
    return tuple(out)


def load_subport_settings(config: Any) -> SubPortSettings:
    """Validate ``config.bundle_settings["control-panel"]["proxies"]`` into SubPortSettings."""
    bundles = getattr(config, "bundle_settings", None) or {}
    panel = bundles.get(_SETTINGS_BUNDLE, {}) if isinstance(bundles, Mapping) else {}
    raw = panel.get(_SETTINGS_KEY, {}) if isinstance(panel, Mapping) else {}
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"bundle_settings[{_SETTINGS_BUNDLE!r}][{_SETTINGS_KEY!r}] must be a mapping.")
    return SubPortSettings.model_validate(dict(raw))


def _has_proxy_path_traversal(path: str) -> bool:
    """Return True when a request path contains raw/encoded ``..`` segments, backslashes, or controls."""
    if not isinstance(path, str):
        return True
    probe = path
    for _ in range(4):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in probe) or "\\" in probe:
            return True
        if any(seg == ".." for seg in probe.split("/")):
            return True
        decoded = unquote(probe)
        if decoded == probe:
            return False
        probe = decoded
    return True


def _canonical_proxy_path(path: str) -> str:
    """Normalize slashes, dot-segments, and percent-encoded separators before matching path rules."""
    probe = path
    for _ in range(4):
        decoded = unquote(probe)
        if decoded == probe:
            break
        probe = decoded
    norm = posixpath.normpath("/" + probe.lstrip("/"))
    return norm if norm.startswith("/") else "/" + norm


class HeaderInjection(BaseModel):
    """One upstream header injection rule: which header, which secret, and where it applies.

    ``strip_client`` decides when browser-sent copies of ``header`` are dropped:
    ``always`` (every request), ``on_match`` (whenever the path matches), or ``on_inject``
    (only when a secret value replaces it). ``websocket`` decides whether WebSocket upgrades
    receive the header: ``never``, ``match`` (same path rule as HTTP), or ``always``.
    """

    model_config = ConfigDict(frozen=True)

    header: str = Field(min_length=1)
    secret_ref: SecretRef | None = None
    value_prefix: str = ""
    path_prefix: str | None = None
    strip_client: Literal["always", "on_match", "on_inject"] = "on_match"
    websocket: Literal["never", "match", "always"] = "match"

    def applies(self, path: str, *, websocket: bool = False) -> bool:
        """Return True when this rule targets a request path (segment-boundary prefix match)."""
        if websocket:
            if self.websocket == "never":
                return False
            if self.websocket == "always":
                return True
        prefix = self.path_prefix
        if prefix is None:
            return True
        if _has_proxy_path_traversal(path):
            return False
        norm = _canonical_proxy_path(path)
        clean_prefix = prefix.rstrip("/") or "/"
        return norm == clean_prefix or norm.startswith(clean_prefix + "/")


def injection_rules(spec: SubPortProxySpec, settings: SubPortSettings) -> tuple[HeaderInjection, ...]:
    """Return the ordered header-injection rules for a proxy, selected by proxy name."""
    rules: list[HeaderInjection] = []
    if spec.header_inject_secret_ref is not None:
        rules.append(HeaderInjection(
            header=spec.header_inject_name,
            secret_ref=spec.header_inject_secret_ref,
            value_prefix=spec.header_inject_prefix,
        ))
    if spec.name == "cpa" and settings.cpa_management_key is not None:
        for prefix in (CPA_ADMIN_PREFIX, CPA_V8_ADMIN_PREFIX):
            rules.append(HeaderInjection(
                header="Authorization",
                secret_ref=settings.cpa_management_key,
                value_prefix="Bearer ",
                path_prefix=prefix,
                strip_client="on_inject",
                websocket="never",
            ))
    if spec.name == "bifrost":
        rules.append(HeaderInjection(
            header=BIFROST_TOKEN_HEADER,
            secret_ref=settings.bifrost_setup_token,
            path_prefix=BIFROST_ADMIN_PREFIX,
            strip_client="always",
            websocket="always",
        ))
    return tuple(rules)
