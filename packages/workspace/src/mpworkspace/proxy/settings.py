"""Declarative sub-port proxy specs, operator settings, and the header-injection rule table."""

from __future__ import annotations

from collections.abc import Mapping
import os
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.credentials import SecretRef

CPA_ADMIN_PREFIX = "/v0/management"
BIFROST_ADMIN_PREFIX = "/api"
BIFROST_TOKEN_HEADER = "X-Bifrost-Setup-Token"
A2A_DEFAULT_USERNAME = "admin"
A2A_ENV_USERNAME_KEY = "ADMIN_USERNAME"
A2A_ENV_PASSWORD_KEY = "ADMIN_PASSWORD"
PROXY_LOG_ENV = "WORKSPACE_PROXY_LOG"
_SETTINGS_BUNDLE = "control-panel"
_SETTINGS_KEY = "proxies"


class SubPortProxySpec(BaseModel):
    """Declarative specification for one workspace-managed sub-port reverse proxy."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=32)
    port_offset: int = Field(ge=1, le=1000)
    upstream_url: str = Field(min_length=1)
    embed_only: bool = False
    serve_offset: int = Field(default=3, ge=1, le=1000)
    header_inject_secret_ref: SecretRef | None = None
    header_inject_name: str = "Authorization"
    header_inject_prefix: str = "Bearer "

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        clean = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", clean):
            raise ValueError("SubPortProxySpec.name must match [a-z0-9_-]{1,32}.")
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

    Port offsets match the browser's ``proxyBase(offset)`` arithmetic (main port + offset);
    each serve entrance sits at proxy port + 3.
    """
    overrides = {k.strip().lower(): v for k, v in (upstream_overrides or {}).items()}
    base_specs = (
        ("bifrost", 1, "http://127.0.0.1:19000", False, 4),
        ("cpa", 2, "http://127.0.0.1:8317", True, 5),
        ("code", 6, "http://127.0.0.1:19100", False, 9),
        ("a2a", 7, "http://127.0.0.1:2048", True, 10),
    )
    return tuple(
        SubPortProxySpec(
            name=name,
            port_offset=port_offset,
            upstream_url=overrides.get(name, default_url),
            embed_only=embed_only,
            serve_offset=serve_offset,
        )
        for name, port_offset, default_url, embed_only, serve_offset in base_specs
    )


class SubPortSettings(BaseModel):
    """Operator settings for the sub-port proxies (``bundle_settings["control-panel"]["proxies"]``).

    Secrets are SecretRef declarations only; values are resolved per request through
    ``CredentialBroker``. An absent or empty secret disables the matching injection.
    ``a2a_env_file`` names the AIStudio2API dotenv file (``ADMIN_USERNAME``/``ADMIN_PASSWORD``)
    used when the explicit a2a SecretRefs are not declared. ``request_timeout_s`` bounds every
    proxied exchange except the a2a event stream (``a2a_stream_max_seconds``). ``proxy_log``
    overrides the ``WORKSPACE_PROXY_LOG`` diagnostics mode. ``legacy_code_owner_file`` is the
    previous release's code-owner snapshot, imported once when the current state file is absent.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    cpa_management_key: SecretRef | None = None
    cpa_auto_login: bool = True
    bifrost_setup_token: SecretRef | None = None
    a2a_admin_username: SecretRef | None = None
    a2a_admin_password: SecretRef | None = None
    a2a_env_file: str | None = Field(default=None, min_length=1)
    a2a_stream_max_seconds: float = Field(default=300.0, gt=0, le=3600, allow_inf_nan=False)
    request_timeout_s: float = Field(default=60.0, gt=0, le=3600, allow_inf_nan=False)
    proxy_log: Literal["off", "key", "all"] | None = None
    legacy_code_owner_file: str | None = Field(default=None, min_length=1)

    def a2a_credential_refs(self) -> tuple[SecretRef | None, SecretRef | None]:
        """Return the (username, password) refs: explicit declarations first, else the a2a dotenv file."""
        username, password = self.a2a_admin_username, self.a2a_admin_password
        if self.a2a_env_file is not None:
            if password is None:
                password = SecretRef(name="a2a-admin-password", source="dotenv_key",
                                     location=self.a2a_env_file, key=A2A_ENV_PASSWORD_KEY)
            if username is None:
                username = SecretRef(name="a2a-admin-username", source="dotenv_key",
                                     location=self.a2a_env_file, key=A2A_ENV_USERNAME_KEY)
        return username, password

    def proxy_log_mode(self, env: Mapping[str, str] | None = None) -> str:
        """Return the diagnostics mode: the setting, else ``WORKSPACE_PROXY_LOG`` (unset=off, all, other=key)."""
        if self.proxy_log is not None:
            return self.proxy_log
        raw = (os.environ if env is None else env).get(PROXY_LOG_ENV, "").strip()
        if not raw:
            return "off"
        return "all" if raw == "all" else "key"


def missing_secret_warnings(spec_name: str, settings: SubPortSettings, broker: Any) -> tuple[str, ...]:
    """Describe each server-held secret this proxy needs that is undeclared, absent, or unreadable."""
    wanted: list[tuple[str, SecretRef | None, str]] = []
    if spec_name == "cpa":
        wanted.append(("CPA management key", settings.cpa_management_key, "cpa_management_key"))
    elif spec_name == "bifrost":
        wanted.append(("Bifrost setup token", settings.bifrost_setup_token, "bifrost_setup_token"))
    elif spec_name == "a2a":
        wanted.append(("AIStudio2API admin password", settings.a2a_credential_refs()[1],
                       "a2a_admin_password or a2a_env_file"))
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
        return path == prefix or path.startswith(prefix.rstrip("/") + "/")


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
        rules.append(HeaderInjection(
            header="Authorization",
            secret_ref=settings.cpa_management_key,
            value_prefix="Bearer ",
            path_prefix=CPA_ADMIN_PREFIX,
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
