"""Typed host settings: anchor app identity, anchored tmux job, retired anchors, stale restarts."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import platform
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.paths import default_state_dir_str
from mpcore.resource import ResourceSpec, SnapshotLoader

_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,154}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_SOCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+)\}")
_CODECS = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}

FULL_DISK_ACCESS_SETTINGS_URL = "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles"
TCC_ANCHOR_BIN_ENV = "MACTRL_TCC_ANCHOR_BIN"
HOMEBREW_SRC_ENV = "MACTRL_HOMEBREW_SRC"


def _default_brew_prefix(env: Mapping[str, str] | None = None) -> str:
    source_env = os.environ if env is None else env
    return source_env.get("MACTRL_BREW_PREFIX") or source_env.get("MACOS_PLATFORM_BREW_PREFIX") or (
        "/opt/homebrew" if platform.machine() == "arm64" else "/usr/local"
    )


def default_tcc_anchor_payload(env: Mapping[str, str] | None = None) -> str:
    """Default path to Homebrew's compiled `tcc-anchor` helper, honoring `MACTRL_TCC_ANCHOR_BIN`."""
    source_env = os.environ if env is None else env
    explicit = (source_env.get(TCC_ANCHOR_BIN_ENV) or "").strip()
    if explicit and "\x00" not in explicit and (explicit.startswith("/") or explicit.startswith("~/")):
        return explicit
    hb_src = (source_env.get(HOMEBREW_SRC_ENV) or "").strip()
    if hb_src and "\x00" not in hb_src:
        sibling = Path(hb_src).expanduser().parent / "tcc-anchor" / "tcc-anchor"
        if sibling.is_file():
            return str(sibling)
    return f"{_default_brew_prefix(source_env)}/opt/mactrl/libexec/tcc-anchor/tcc-anchor"


def expand(path: str) -> Path:
    """Expand a leading '~/' against the current user's home; other paths must be absolute."""
    if path.startswith("~/"):
        return Path(os.path.expanduser(path))
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError(f"expected an absolute path or '~/': {path!r}")
    return candidate


def _path_text(value: str) -> str:
    if not value or "\x00" in value or not (value.startswith("/") or value.startswith("~/")):
        raise ValueError("paths must be absolute or start with '~/' and contain no NUL")
    return value


class AnchorAppSettings(BaseModel):
    """Identity of the one-time-signed TCC anchor app bundle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    app_path: str = "~/Applications/Platform Host.app"
    executable_name: str = "platform-host"
    bundle_id: str = "org.macos-platform.host"
    display_name: str = "Platform Host"
    payload: str = Field(default_factory=default_tcc_anchor_payload)
    fda_probe_path: str = "~/Library/Application Support/com.apple.TCC"
    probe_timeout: float = Field(default=8.0, gt=0, le=120)

    @field_validator("app_path")
    @classmethod
    def _app(cls, value: str) -> str:
        _path_text(value)
        if not value.endswith(".app"):
            raise ValueError("app_path must name an .app bundle")
        return value

    @field_validator("payload", "fda_probe_path")
    @classmethod
    def _paths(cls, value: str) -> str:
        return _path_text(value)

    @field_validator("bundle_id")
    @classmethod
    def _bundle(cls, value: str) -> str:
        if not _BUNDLE_ID_RE.fullmatch(value) or ".." in value:
            raise ValueError("bundle_id must be a reverse-DNS identifier")
        return value

    @field_validator("executable_name", "display_name")
    @classmethod
    def _names(cls, value: str) -> str:
        if not _NAME_RE.fullmatch(value):
            raise ValueError("names must be short printable identifiers")
        return value

    @property
    def app(self) -> Path:
        return expand(self.app_path)

    @property
    def executable(self) -> Path:
        return self.app / "Contents" / "MacOS" / self.executable_name


class TmuxAnchorSettings(BaseModel):
    """The tmux server job supervised by the anchor, and how its windows reopen."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str = "org.macos-platform.tmux"
    socket: str = "claude"
    session: str = "code"
    tmux_bin: str = "/opt/homebrew/bin/tmux"
    plist_dir: str = "~/Library/LaunchAgents"
    config_path: str | None = None
    launcher_command: list[str] = Field(default_factory=list)
    resume_command: list[str] = Field(default_factory=list)
    after_migration: list[list[str]] = Field(default_factory=list)
    retired_labels: list[str] = Field(default_factory=list)
    retired_apps: list[str] = Field(default_factory=list)
    retired_rc_markers: list[str] = Field(default_factory=list)

    @field_validator("socket", "session")
    @classmethod
    def _socket(cls, value: str) -> str:
        if not _SOCKET_RE.fullmatch(value):
            raise ValueError("tmux socket and session names must be simple identifiers")
        return value

    @field_validator("tmux_bin", "plist_dir")
    @classmethod
    def _paths(cls, value: str) -> str:
        return _path_text(value)

    @field_validator("resume_command")
    @classmethod
    def _resume(cls, value: list[str]) -> list[str]:
        if value and not {"{proj}", "{sid}"} <= set(value):
            raise ValueError("resume_command must contain the '{proj}' and '{sid}' placeholders")
        return value


class StaleRestartSettings(BaseModel):
    """Child commands never restarted automatically and processes only reported."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    manual_commands: list[str] = Field(default_factory=lambda: ["tmux"])
    report_patterns: list[str] = Field(default_factory=list)
    scan_prefixes: list[str] = Field(default_factory=lambda: ["org.macos-platform."])
    wait_seconds: float = Field(default=40.0, gt=0, le=600)


class ServiceLabels(BaseModel):
    """Labels of the profile services the host commands act on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    codeserver: str = "org.macos-platform.codeserver"
    lanproxy: str = "org.macos-platform.lanproxy"
    vpnbox: str = "org.macos-platform.vpnbox"
    tailscaled: str = "org.macos-platform.tailscaled"
    sshd: str = "org.macos-platform.sshd"


class SshClientSettings(BaseModel):
    """The managed Include block of the user's SSH client config."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    config: str = "~/.ssh/config"
    include_glob: str
    retired_markers: list[str] = Field(default_factory=list)


class VpnboxSettings(BaseModel):
    """Declared vpnbox profiles and image."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profiles: str
    image: str = "macos-platform-vpnbox"
    account: str = "<account>"


class HostSettings(BaseModel):
    """Root host settings document (config-private `host/host.yaml`); relative paths resolve against its directory."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    anchor: AnchorAppSettings = Field(default_factory=AnchorAppSettings)
    tmux: TmuxAnchorSettings | None = None
    stale: StaleRestartSettings = Field(default_factory=StaleRestartSettings)
    labels: ServiceLabels = Field(default_factory=ServiceLabels)
    ssh: SshClientSettings | None = None
    vpnbox: VpnboxSettings | None = None
    codeserver_settings: str | None = None
    staging_dir: str = default_state_dir_str("launchd-daemons")


HOST_DIR_ENV = "MACTRL_HOST_DIR"
LEGACY_HOST_DIR_ENV = "MACOS_PLATFORM_HOST_DIR"
HOST_SETTINGS_FILE = "host.yaml"


def _expand_templates(value: Any, variables: Mapping[str, str]) -> Any:
    from mpcore.plugin_manifest import expand_templates

    return expand_templates(value, variables, pattern=_PLACEHOLDER_RE)


def host_template_vars(target: Path, profile: object | None = None) -> dict[str, str]:
    """Build standard `{home}`, `{host_dir}`, `{profile_dir}`, `{state_dir}`, `{cache_dir}`, `{local_bin}`, `{brew_prefix}`, `{tcc_anchor_bin}`."""
    home = Path.home()
    variables: dict[str, str] = {
        "home": str(home),
        "local_bin": str(home / ".local" / "bin"),
        "brew_prefix": _default_brew_prefix(),
        "tcc_anchor_bin": default_tcc_anchor_payload(),
        "host_dir": str(target.expanduser().resolve().parent),
    }
    if profile is not None:
        profile_path = getattr(profile, "profile_path", None)
        if profile_path:
            resolved_profile = Path(str(profile_path)).expanduser().absolute()
            variables["profile"] = str(resolved_profile)
            variables["profile_dir"] = str(resolved_profile.parent)
        state_dir = getattr(profile, "state_dir", None)
        if state_dir:
            variables["state_dir"] = str(Path(str(state_dir)).expanduser())
        cache_dir = getattr(profile, "cache_dir", None)
        if cache_dir:
            variables["cache_dir"] = str(Path(str(cache_dir)).expanduser())
    return variables


def host_dir(profile: object) -> Path | None:
    """Directory holding host.yaml: $MACTRL_HOST_DIR (or legacy $MACOS_PLATFORM_HOST_DIR),
    machine.host_dir, or <config root>/host.

    The config root is the parent of the profile's declared machine.packages_dir or
    machine.shell_dir (both live directly under the private configuration root).
    """
    override = os.environ.get(HOST_DIR_ENV) or os.environ.get(LEGACY_HOST_DIR_ENV)
    if override:
        return Path(override).expanduser()
    machine = getattr(profile, "machine", None)
    explicit = getattr(machine, "host_dir", None)
    if explicit:
        return Path(explicit).expanduser()
    for attr in ("packages_dir", "shell_dir"):
        value = getattr(machine, attr, None)
        if value:
            return Path(value).expanduser().parent / "host"
    return None


def resolve_path(text: str, base: Path) -> Path:
    """Expand '~/' and anchor relative paths at the host settings directory."""
    if text.startswith("~/"):
        return Path(os.path.expanduser(text))
    path = Path(text)
    return path if path.is_absolute() else (base / path)


def settings_for_profile(profile: object) -> tuple[HostSettings, Path] | None:
    """Load host.yaml for a machine profile; None when the profile declares no host directory or file."""
    directory = host_dir(profile)
    if directory is None or not (directory / HOST_SETTINGS_FILE).is_file():
        return None
    target = directory / HOST_SETTINGS_FILE
    return load_host_settings(target, template_vars=host_template_vars(target, profile)), directory


def load_host_settings(
    path: Path | str,
    *,
    template_vars: Mapping[str, str] | None = None,
) -> HostSettings:
    """Load and validate a host settings file (YAML, JSON or TOML), expanding path placeholders."""
    target = Path(path)
    codec = _CODECS.get(target.suffix.lower())
    if codec is None:
        raise ValueError("expected a .yaml, .yml, .json or .toml host settings file")
    raw = SnapshotLoader(ResourceSpec(path=target, codec=codec)).load().value
    variables = host_template_vars(target) if template_vars is None else dict(template_vars)
    expanded = _expand_templates(raw, variables)
    return HostSettings.model_validate(expanded)
