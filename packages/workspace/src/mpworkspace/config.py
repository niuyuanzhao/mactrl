"""Typed workspace configuration and password derivation."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import secrets
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_TMUX_SOCKET = "claude"


class OptionalModules(BaseModel):
    """Opt-in declarations for extensions outside the workspace core."""

    documents: bool = False
    translation: bool = False
    explainer: bool = False
    knowledge: bool = False
    voice: bool = False
    admin: bool = False


class WorkspaceConfig(BaseModel):
    """Local roots, explicit browser trust, and core service settings.

    ``require_password`` disables the loopback bypass, so every request must present
    a session cookie, Basic credentials, or a Tailscale-serve identity. Non-loopback
    requests always require credentials regardless of this flag.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    docs_root: Path
    state_dir: Path
    cache_dir: Path
    static_dir: Path | None = None
    allowed_origins: set[str] = Field(default_factory=set)
    require_password: bool = False
    password_salt: bytes | None = Field(default=None, repr=False, exclude=True)
    password_hash: bytes | None = Field(default=None, repr=False, exclude=True)
    password_record: str | None = Field(default=None, repr=False, exclude=True)
    cookie_secret: str = Field(default_factory=lambda: secrets.token_hex(32), min_length=1, repr=False, exclude=True)
    tmux_socket: str = DEFAULT_TMUX_SOCKET
    use_tmux: bool = False
    public_port: int | None = None
    extra_hosts: tuple[str, ...] = ()
    sessions_root: Path | None = None
    claude_select: str | None = None
    systerm_key_path: Path | None = None
    ui_prefs_file: Path | None = None
    stat_ttl_seconds: float = Field(default=1.5, ge=0, allow_inf_nan=False)
    modules: OptionalModules = Field(default_factory=OptionalModules)
    bundle_settings: Mapping[str, Mapping[str, Any]] = Field(default_factory=dict)
    bundle_settings_file: Path | None = None
    web_apps_file: Path | None = None

    @field_validator("static_dir")
    @classmethod
    def _validate_static_dir(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        text = str(value)
        if not text or "\x00" in text or ".." in value.parts:
            raise ValueError("static_dir must be a clean directory path without NUL or '..'.")
        return value

    @field_validator("ui_prefs_file")
    @classmethod
    def _validate_ui_prefs_file(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        text = str(value)
        if not text or "\x00" in text or ".." in value.parts:
            raise ValueError("ui_prefs_file must be a clean file path without NUL or '..'.")
        return value

    @field_validator("tmux_socket")
    @classmethod
    def _validate_tmux_socket(cls, value: str) -> str:
        if not isinstance(value, str) or not value or "\x00" in value or "/" in value or value.startswith("-"):
            raise ValueError("tmux_socket must be a plain socket name.")
        return value

    @field_validator("bundle_settings")
    @classmethod
    def _validate_bundle_settings(cls, value: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
        clean: dict[str, dict[str, Any]] = {}
        for name, section in value.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("bundle_settings keys must be nonempty bundle names.")
            if not isinstance(section, Mapping):
                raise ValueError(f"bundle_settings[{name!r}] must be a mapping.")
            clean[name.strip().lower()] = dict(section)
        return clean

    def resolved_web_apps_path(self) -> Path | None:
        """Return the override or the WebApp file beside the bundle-settings declaration."""
        from mpworkspace.web_apps import resolve_web_apps_path

        return resolve_web_apps_path(self.web_apps_file, self.bundle_settings_file)

    def resolved_systerm_key_path(self) -> Path:
        """Return the systerm panel HMAC key path shared with claude-select."""
        return self.systerm_key_path if self.systerm_key_path is not None else self.state_dir / "systerm-panel.key"

    def resolved_ui_prefs_path(self) -> Path:
        """Return the YAML file storing user workspace UI layout preferences."""
        return self.ui_prefs_file if self.ui_prefs_file is not None else self.state_dir / "workspace-ui.yaml"


def hash_password(password: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    """Derive a password hash, generating a random salt when omitted."""
    if salt is None:
        salt = secrets.token_bytes(16)
    return salt, hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)
