"""Machine-level settings for the Claude integration phases and legacy commands.

The file is named by ``MPCLAUDE_SETTINGS`` (wins) or the machine profile (``machine.claude_settings``)
and lives in private configuration. Relative paths resolve against the file. Every field is
optional; phases that need a missing value report ``skipped`` with the field name.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from mpcore.paths import state_dir as _core_state_dir

from .claude_profile import DEFAULT_GATEWAY_URL, DEFAULT_WORKSPACE_URL

SETTINGS_ENV = "MPCLAUDE_SETTINGS"
DEFAULT_MEMORY_AUTO_REVIEW = True
_PATH_FIELDS = (
    "global_claude_md",
    "claude_select_tools_source",
    "gateway_routes",
    "yolonot_data_root",
    "knowledge_vault",
    "workspace_bundle_settings",
    "memory_dir",
    "egress_ca_cert",
)


_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SECRET_ENV_KEY_RE = re.compile(
    r"(?:^|_)(?:TOKEN|KEY|SECRET|PASSWORD|PASSWD|AUTH|COOKIE|CREDENTIAL)S?(?:_|$)",
    re.ASCII,
)


class ClaudeIntegrationSettings(BaseModel):
    """Paths and loopback URLs the Claude phases need; nothing here is secret."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    global_claude_md: Path | None = None
    claude_select_tools_source: Path | None = None
    legacy_block_names: tuple[str, ...] = ()
    workspace_url: str = DEFAULT_WORKSPACE_URL
    gateway_url: str = DEFAULT_GATEWAY_URL
    gateway_routes: Path | None = None
    legacy_markers: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    yolonot_data_root: Path | None = None
    knowledge_vault: Path | None = None
    workspace_bundle_settings: Path | None = None
    memory_dir: Path | None = None
    memory_auto_review: bool = Field(default=DEFAULT_MEMORY_AUTO_REVIEW, strict=True)
    egress_ca_cert: Path | None = None
    settings_env: dict[str, str] = Field(default_factory=dict)

    @field_validator("memory_dir", "egress_ca_cert")
    @classmethod
    def _plain_path(cls, value: Path | None) -> Path | None:
        return None if value is None else Path(os.path.abspath(value.expanduser()))

    @field_validator("settings_env", mode="before")
    @classmethod
    def _clean_settings_env(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("settings_env must be a mapping of environment names to values.")
        out: dict[str, str] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key).strip()
            if not _ENV_KEY_RE.fullmatch(key):
                raise ValueError(f"Invalid settings_env key: {raw_key!r}")
            if _SECRET_ENV_KEY_RE.search(key):
                raise ValueError(f"settings_env must not hold secrets: {key}")
            if isinstance(raw_val, bool) or not isinstance(raw_val, (str, int)):
                raise ValueError(f"settings_env.{key} must be a non-empty string or integer.")
            text = str(raw_val).strip()
            if not text:
                raise ValueError(f"settings_env.{key} must not be empty.")
            out[key] = text
        return out

    @field_validator("workspace_url", "gateway_url")
    @classmethod
    def _loopback(cls, value: str) -> str:
        if not value.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("Hook and audit URLs must be loopback http URLs.")
        return value.rstrip("/")


_PLACEHOLDER_RE = re.compile(r"\{(home|config_dir|state_dir)\}")
_FIELD_ALIASES = {
    "claude_md_source": "global_claude_md",
    "select_tools_source": "claude_select_tools_source",
}


def _expand_placeholders(raw: str, *, env: Mapping[str, str] | None = None) -> str:
    if "{" not in raw:
        return raw
    source = os.environ if env is None else env
    home = Path(source.get("HOME") or Path.home())
    xdg_cfg = (source.get("XDG_CONFIG_HOME") or "").strip()
    cfg_dir = Path(xdg_cfg).expanduser() if xdg_cfg else home / ".config"
    st_dir = _core_state_dir(env=source, override_envs=("MPCLAUDE_STATE_DIR",))
    values = {"home": str(home), "config_dir": str(cfg_dir), "state_dir": str(st_dir)}
    return _PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], raw)


def _normalize_legacy_markers(raw: Any) -> dict[str, tuple[str, ...]]:
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        out: dict[str, tuple[str, ...]] = {}
        for owner, vals in raw.items():
            if isinstance(vals, str):
                out[str(owner)] = (vals,)
            elif isinstance(vals, (list, tuple)):
                out[str(owner)] = tuple(str(v) for v in vals if str(v))
        return out
    if isinstance(raw, (list, tuple)):
        out = {}
        for item in raw:
            if not isinstance(item, str) or "=" not in item:
                raise ValueError(f"legacy_marker entry must be OWNER=MARKER: {item!r}")
            owner, _, marker = item.partition("=")
            if owner and marker:
                out[owner] = (*out.get(owner, ()), marker)
        return out
    raise ValueError("legacy_markers must be a mapping or list of OWNER=MARKER strings.")


def load_settings_file(path: Path, *, env: Mapping[str, str] | None = None) -> ClaudeIntegrationSettings:
    """Load and validate the YAML/JSON settings file, anchoring relative paths at its directory."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must contain a mapping.")
    data: dict[str, Any] = {}
    for key, val in raw.items():
        if key == "legacy_marker":
            merged = _normalize_legacy_markers(val)
            existing = _normalize_legacy_markers(data.get("legacy_markers"))
            for owner, items in merged.items():
                existing[owner] = tuple(dict.fromkeys((*existing.get(owner, ()), *items)))
            data["legacy_markers"] = existing
            continue
        target_key = _FIELD_ALIASES.get(str(key), str(key))
        data[target_key] = val
    if "legacy_markers" in data:
        data["legacy_markers"] = _normalize_legacy_markers(data["legacy_markers"])
    for field in _PATH_FIELDS:
        if isinstance(data.get(field), str):
            expanded = _expand_placeholders(data[field], env=env)
            value = Path(expanded).expanduser()
            data[field] = value if value.is_absolute() else (path.parent / value)
    for url_field in ("workspace_url", "gateway_url"):
        if isinstance(data.get(url_field), str):
            data[url_field] = _expand_placeholders(data[url_field], env=env)
    return ClaudeIntegrationSettings.model_validate(data)


def resolve_settings(
    profile: Any = None,
    env: Mapping[str, str] | None = None,
    *,
    settings_path: Path | str | None = None,
) -> ClaudeIntegrationSettings:
    """Settings from explicit ``settings_path``, else ``$MPCLAUDE_SETTINGS``, else profile, else defaults."""
    source = os.environ if env is None else env
    machine = getattr(profile, "machine", None)
    declared = settings_path or source.get(SETTINGS_ENV) or getattr(machine, "claude_settings", None)
    if not declared:
        return ClaudeIntegrationSettings()
    raw_str = str(declared).strip()
    if not raw_str or ("{" in raw_str and "}" in raw_str):
        return ClaudeIntegrationSettings()
    path = Path(raw_str).expanduser()
    if not path.is_file():
        if settings_path is not None:
            raise FileNotFoundError(f"Claude integration settings file not found: {path}")
        return ClaudeIntegrationSettings()
    return load_settings_file(path, env=source)
