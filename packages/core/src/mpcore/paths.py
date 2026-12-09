"""Single path authority for platform state, cache, config, and Homebrew prefix roots.

Precedence for mutable state and cache roots:
    explicit argument > package-specific override env(s) > MACTRL_{STATE,CACHE}_DIR > default.

Config root (user-chosen; no hardcoded default location):
    explicit argument > MACTRL_CONFIG_DIR > loaded profile directory > None.
Symlinks in the config directory are followed as-is; no local copy or projection is created.

All functions are pure with respect to an optional ``env`` mapping so callers and tests never
need to mutate ``os.environ``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import platform

APP_NAME = "mactrl"
STATE_DIR_ENV = "MACTRL_STATE_DIR"
CACHE_DIR_ENV = "MACTRL_CACHE_DIR"
CONFIG_DIR_ENV = "MACTRL_CONFIG_DIR"
PROFILE_ENV_VARS: tuple[str, ...] = ("MACTRL_PROFILE", "MACCTL_PROFILE")
BREW_PREFIX_ENV_VARS: tuple[str, ...] = (
    "MACTRL_BREW_PREFIX",
    "MACOS_PLATFORM_BREW_PREFIX",
    "HOMEBREW_PREFIX",
)

_DEFAULT_STATE_PARTS: tuple[str, ...] = ("Library", "Application Support", APP_NAME)
_DEFAULT_CACHE_PARTS: tuple[str, ...] = ("Library", "Caches", APP_NAME)


def _source_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _resolve_home(env: Mapping[str, str], home: Path | str | None) -> Path:
    if home is not None:
        return Path(home)
    raw = (env.get("HOME") or "").strip()
    return Path(raw) if raw else Path.home()


def _expand_path(raw: Path | str, home: Path) -> Path:
    text = os.fspath(raw).strip()
    if not text or "\x00" in text:
        raise ValueError("Path must be a non-empty string without NUL bytes.")
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    return Path(text).expanduser()


def _validate_subpath(plugin: str) -> tuple[str, ...]:
    if not isinstance(plugin, str) or not plugin.strip() or "\x00" in plugin:
        raise ValueError(f"Plugin subdirectory name must be non-empty without NUL: {plugin!r}")
    if plugin.startswith(("/", "~")) or "\\" in plugin:
        raise ValueError(f"Plugin subdirectory must be a relative path: {plugin!r}")
    parts = tuple(part for part in plugin.split("/") if part)
    if not parts or any(part in (".", "..") for part in parts):
        raise ValueError(f"Plugin subdirectory must not contain '.' or '..': {plugin!r}")
    return parts


def default_state_dir_str(*subpaths: str) -> str:
    """Return the tilde-prefixed default state directory string (for config schema defaults)."""
    validated = [seg for sub in subpaths for seg in _validate_subpath(sub)]
    return "~/" + "/".join((*_DEFAULT_STATE_PARTS, *validated))


def default_cache_dir_str(*subpaths: str) -> str:
    """Return the tilde-prefixed default cache directory string (for config schema defaults)."""
    validated = [seg for sub in subpaths for seg in _validate_subpath(sub)]
    return "~/" + "/".join((*_DEFAULT_CACHE_PARTS, *validated))


def _resolve_root_dir(
    explicit: Path | str | None,
    *,
    env: Mapping[str, str] | None,
    override_envs: Sequence[str],
    home: Path | str | None,
    env_var: str,
    default_parts: tuple[str, ...],
) -> Path:
    source = _source_env(env)
    user_home = _resolve_home(source, home)
    if explicit is not None and str(explicit).strip():
        return _expand_path(explicit, user_home)
    for key in (*override_envs, env_var):
        configured = (source.get(key) or "").strip()
        if configured:
            return _expand_path(configured, user_home)
    return user_home.joinpath(*default_parts)


def state_dir(
    explicit: Path | str | None = None, *, env: Mapping[str, str] | None = None,
    override_envs: Sequence[str] = (), home: Path | str | None = None,
) -> Path:
    """Resolve the platform state root directory (explicit > override_envs > MACTRL_STATE_DIR > default)."""
    return _resolve_root_dir(
        explicit, env=env, override_envs=override_envs, home=home,
        env_var=STATE_DIR_ENV, default_parts=_DEFAULT_STATE_PARTS,
    )


def cache_dir(
    explicit: Path | str | None = None, *, env: Mapping[str, str] | None = None,
    override_envs: Sequence[str] = (), home: Path | str | None = None,
) -> Path:
    """Resolve the platform regenerable cache root directory (explicit > override_envs > MACTRL_CACHE_DIR > default)."""
    return _resolve_root_dir(
        explicit, env=env, override_envs=override_envs, home=home,
        env_var=CACHE_DIR_ENV, default_parts=_DEFAULT_CACHE_PARTS,
    )


def config_dir(
    explicit: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    profile_path: Path | str | None = None,
    home: Path | str | None = None,
) -> Path | None:
    """Resolve the user-chosen configuration directory without inventing a hardcoded default.

    Precedence: ``explicit`` > ``MACTRL_CONFIG_DIR`` > parent directory of ``profile_path`` (or
    ``MACTRL_PROFILE`` / ``MACCTL_PROFILE`` in ``env``) > ``None``. Symlinks are preserved/followed
    by callers directly rather than copied to a local projection.
    """
    source = _source_env(env)
    user_home = _resolve_home(source, home)
    if explicit is not None and str(explicit).strip():
        return _expand_path(explicit, user_home)
    configured = (source.get(CONFIG_DIR_ENV) or "").strip()
    if configured:
        return _expand_path(configured, user_home)
    raw_profile = profile_path
    if raw_profile is None or not str(raw_profile).strip():
        for key in PROFILE_ENV_VARS:
            candidate = (source.get(key) or "").strip()
            if candidate:
                raw_profile = candidate
                break
    if raw_profile is not None and str(raw_profile).strip():
        return _expand_path(raw_profile, user_home).parent
    return None


def plugin_state_dir(
    plugin: str, *, explicit: Path | str | None = None, env: Mapping[str, str] | None = None,
    override_envs: Sequence[str] = (), home: Path | str | None = None,
) -> Path:
    """Return ``<state_dir>/<plugin>`` using canonical state root precedence."""
    return state_dir(explicit=explicit, env=env, override_envs=override_envs, home=home).joinpath(
        *_validate_subpath(plugin)
    )


def plugin_cache_dir(
    plugin: str, *, explicit: Path | str | None = None, env: Mapping[str, str] | None = None,
    override_envs: Sequence[str] = (), home: Path | str | None = None,
) -> Path:
    """Return ``<cache_dir>/<plugin>`` using canonical cache root precedence."""
    return cache_dir(explicit=explicit, env=env, override_envs=override_envs, home=home).joinpath(
        *_validate_subpath(plugin)
    )


def brew_prefix(
    explicit: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    machine: str | None = None,
    home: Path | str | None = None,
) -> Path:
    """Resolve the Homebrew prefix.

    Precedence: ``explicit`` > ``MACTRL_BREW_PREFIX`` > ``MACOS_PLATFORM_BREW_PREFIX``
    > ``HOMEBREW_PREFIX`` > ``/opt/homebrew`` (arm64) or ``/usr/local``.
    """
    source = _source_env(env)
    user_home = _resolve_home(source, home)
    if explicit is not None and str(explicit).strip():
        return _expand_path(explicit, user_home)
    for key in BREW_PREFIX_ENV_VARS:
        configured = (source.get(key) or "").strip()
        if configured:
            return _expand_path(configured, user_home)
    arch = platform.machine() if machine is None else machine
    return Path("/opt/homebrew" if arch == "arm64" else "/usr/local")


def profile_env_vars(
    *,
    state: Path | str | None = None,
    cache: Path | str | None = None,
    config: Path | str | None = None,
    profile_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> dict[str, str]:
    """Build the canonical ``MACTRL_{STATE,CACHE,CONFIG}_DIR`` environment mapping for a profile."""
    resolved_state = state_dir(explicit=state, env=env, home=home)
    resolved_cache = cache_dir(explicit=cache, env=env, home=home)
    resolved_config = config_dir(explicit=config, env=env, profile_path=profile_path, home=home)
    out = {
        STATE_DIR_ENV: str(resolved_state),
        CACHE_DIR_ENV: str(resolved_cache),
    }
    if resolved_config is not None:
        out[CONFIG_DIR_ENV] = str(resolved_config)
    return out


__all__ = [
    "APP_NAME",
    "BREW_PREFIX_ENV_VARS",
    "CACHE_DIR_ENV",
    "CONFIG_DIR_ENV",
    "PROFILE_ENV_VARS",
    "STATE_DIR_ENV",
    "brew_prefix",
    "cache_dir",
    "config_dir",
    "default_cache_dir_str",
    "default_state_dir_str",
    "plugin_cache_dir",
    "plugin_state_dir",
    "profile_env_vars",
    "state_dir",
]
