"""Typed `bundle_settings["control-panel"]` schema composing every card's section."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpworkspace.control_panel.colab import ColabSettings
from mpworkspace.control_panel.hosts import HostsSettings
from mpworkspace.control_panel.vpn import VpnSettings

BUNDLE_NAME = "control-panel"


def _http_url(value: str | None) -> str | None:
    if value is None:
        return None
    parts = urlsplit(value.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("URL must be http(s) without embedded credentials.")
    return value.strip().rstrip("/")


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class GatewaySettings(_Section):
    """Gateway admin surface (frontdoor port), the Bifrost upstream of the perf card, and the release CLI.

    When ``docker_bin`` + ``docker_config`` are set, the "restart UCP" button runs
    ``docker_bin --config docker_config up gateway``. Otherwise when ``mactrl`` (or legacy
    ``macctl``) is set, it runs ``<bin> run [--profile P] docker up gateway``, unless
    ``restart.ucp`` overrides the argv.
    """

    admin_url: str = "http://127.0.0.1:9223"
    bifrost_url: str | None = None
    docker_bin: str | None = None
    docker_config: Path | None = None
    mactrl: str | None = None
    mactrl_profile: Path | None = None
    macctl: str | None = None
    macctl_profile: Path | None = None

    @field_validator("admin_url", "bifrost_url")
    @classmethod
    def _urls(cls, value: str | None) -> str | None:
        return _http_url(value)

    @field_validator("docker_bin", "mactrl", "macctl")
    @classmethod
    def _absolute_cli(cls, value: str | None) -> str | None:
        if value is not None and (not value.startswith("/") or "\x00" in value):
            raise ValueError("gateway CLI path must be an absolute program path.")
        return value


RESTART_TIMEOUT_S = 900.0
"""Legacy SVC_RESTART_TIMEOUT: a drain-safe release waits for in-flight requests and the new worker."""
RESTART_SERVICES = ("ucp",)
"""Service names the restart endpoint knows (legacy SVC_RESTART keys), configured or not."""


class RestartTarget(_Section):
    """Fixed argv for one restartable service; request strings never reach the command line."""

    argv: list[str] = Field(min_length=1)
    timeout_s: float = Field(default=RESTART_TIMEOUT_S, gt=0, le=3600, allow_inf_nan=False)

    @field_validator("argv")
    @classmethod
    def _absolute_program(cls, value: list[str]) -> list[str]:
        if any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in value):
            raise ValueError("restart argv entries must be nonempty strings.")
        if not value[0].startswith("/"):
            raise ValueError("restart argv[0] must be an absolute program path.")
        return value


class PolicySettings(_Section):
    """Gateway, search and CPA policy files edited in place by the policy cards."""

    routes_file: Path | None = None
    context_overrides_file: Path | None = None
    compaction_file: Path | None = None
    decision_policy_file: Path | None = None
    subagent_policy_file: Path | None = None
    agy_safety_policy_file: Path | None = None
    searxng_rag_policy_file: Path | None = None
    searxng_rag_status_url: str | None = None
    cpa_overrides_file: Path | None = None
    cpa_overrides_status_file: Path | None = None

    @field_validator("searxng_rag_status_url")
    @classmethod
    def _status_url(cls, value: str | None) -> str | None:
        return _http_url(value)


class ClaudeSection(_Section):
    """Claude Code configuration home, CLI and the declaration entrypoints owned by the Claude integration."""

    config_dir: Path | None = None
    claude_bin: str = "claude"
    hook_declarations: str | None = "mpclaude.claude_profile:managed_declarations"
    mcp_declarations: str | None = "mpclaude.mcp:managed_descriptions"
    memory_operations: str | None = "mpclaude.memory_panel:call"
    health_argv: list[str] = Field(default_factory=lambda: ["/bin/zsh", "-lc", "claude mcp list"])
    backups_dirname: str = Field(default="workspace-settings-backups", pattern=r"^[A-Za-z0-9._-]{1,64}$")

    @field_validator("hook_declarations", "mcp_declarations", "memory_operations")
    @classmethod
    def _entrypoint(cls, value: str | None) -> str | None:
        if value is not None and (":" not in value or value.startswith(":") or value.endswith(":")):
            raise ValueError("declaration entrypoints use the 'package.module:callable' form.")
        return value


class GcpCreditsSettings(_Section):
    """External GCP credit reconciler run as a background job (legacy `gcp_credits_reconciler`).

    ``relay_root`` is the checkout holding the ``ts_gcp_relay`` package; the job is not scheduled
    while it is unset. The package is imported from that explicit path, never via ``sys.path``.
    """

    relay_root: Path | None = None
    slot: str = Field(default="all", pattern=r"^[A-Za-z0-9_-]{1,32}$")
    interval_s: float = Field(default=600.0, gt=0, le=86400, allow_inf_nan=False)
    initial_delay_s: float = Field(default=45.0, ge=0, le=3600, allow_inf_nan=False)
    timeout_s: float = Field(default=1800.0, gt=0, le=7200, allow_inf_nan=False)


class WebBridgesSettings(_Section):
    """Optional overrides for upstream URLs declared by the sub-port proxy specs."""

    gw_url: str | None = None
    a2a_url: str | None = None
    login_timeout_s: int = Field(default=600, ge=30, le=3600)
    # Whole account read per bridge, including admin login and one expired-session retry.
    status_timeout_s: float = Field(default=5.0, gt=0, le=10, allow_inf_nan=False)

    @field_validator("gw_url", "a2a_url")
    @classmethod
    def _urls(cls, value: str | None) -> str | None:
        return _http_url(value)


class ServiceAlertsSettings(_Section):
    """Polling budget and alert file (relative files are placed in the workspace state dir)."""

    interval_s: float = Field(default=60.0, gt=0, le=86400, allow_inf_nan=False)
    probe_timeout_s: float = Field(default=15.0, gt=0, le=60, allow_inf_nan=False)
    state_file: Path = Path("service-alerts.json")
    account_key_file: Path = Path("service-alert-account.key")


class ControlPanelSettings(_Section):
    """Root of `bundle_settings["control-panel"]`; `proxies` is validated by `mpworkspace.proxy`."""

    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    web_bridges: WebBridgesSettings = Field(default_factory=WebBridgesSettings)
    alerts: ServiceAlertsSettings = Field(default_factory=ServiceAlertsSettings)
    restart: dict[str, RestartTarget] = Field(default_factory=dict)
    policies: PolicySettings = Field(default_factory=PolicySettings)
    claude: ClaudeSection = Field(default_factory=ClaudeSection)
    hosts: HostsSettings = Field(default_factory=HostsSettings)
    vpn: VpnSettings = Field(default_factory=VpnSettings)
    colab: ColabSettings = Field(default_factory=ColabSettings)
    gcp_credits: GcpCreditsSettings = Field(default_factory=GcpCreditsSettings)
    proxies: dict[str, Any] = Field(default_factory=dict)

    @field_validator("restart")
    @classmethod
    def _service_names(cls, value: dict[str, RestartTarget]) -> dict[str, RestartTarget]:
        for name in value:
            if not isinstance(name, str) or not name.isidentifier():
                raise ValueError("restart service names must be identifiers.")
        return value

    def restart_targets(self) -> dict[str, RestartTarget]:
        """Return configured restart argvs plus the default `ucp` gateway release when configured."""
        targets = dict(self.restart)
        if "ucp" not in targets:
            gw = self.gateway
            if gw.docker_bin is not None and gw.docker_config is not None:
                targets["ucp"] = RestartTarget(
                    argv=[gw.docker_bin, "--config", str(gw.docker_config), "up", "gateway"]
                )
            else:
                cli_bin = gw.mactrl or gw.macctl
                cli_profile = gw.mactrl_profile or gw.macctl_profile
                if cli_bin is not None:
                    profile = ["--profile", str(cli_profile)] if cli_profile else []
                    targets["ucp"] = RestartTarget(argv=[cli_bin, "run", *profile, "docker", "up", "gateway"])
        return targets


def expand_bundle_templates(
    value: Any,
    *,
    home: Path | None = None,
    config_dir: Path | None = None,
    state_dir: Path | None = None,
) -> Any:
    """Recursively expand ``{home}``, ``{config_dir}``, and ``{state_dir}`` placeholders in strings."""
    variables: dict[str, str] = {"home": str((home or Path.home()).expanduser())}
    if config_dir is not None:
        variables["config_dir"] = str(config_dir.expanduser())
    if state_dir is not None:
        variables["state_dir"] = str(state_dir.expanduser())

    def _expand(item: Any) -> Any:
        if isinstance(item, str):
            out = item
            for key, replacement in variables.items():
                token = "{" + key + "}"
                if token in out:
                    out = out.replace(token, replacement)
            return out
        if isinstance(item, Mapping):
            return {str(k): _expand(v) for k, v in item.items()}
        if isinstance(item, list):
            return [_expand(v) for v in item]
        return item

    return _expand(value)


def settings_from_config(config: Any) -> ControlPanelSettings:
    """Validate the control-panel section of `WorkspaceConfig.bundle_settings` (absent means defaults)."""
    sections: Mapping[str, Any] = getattr(config, "bundle_settings", {}) or {}
    raw = sections.get(BUNDLE_NAME, {})
    state_dir = getattr(config, "state_dir", None)
    state_path = Path(state_dir) if state_dir is not None else None
    config_dir_raw = getattr(config, "bundle_settings_dir", None)
    config_dir = Path(config_dir_raw) if config_dir_raw is not None else None
    expanded = expand_bundle_templates(dict(raw), config_dir=config_dir, state_dir=state_path)
    return ControlPanelSettings.model_validate(expanded)
