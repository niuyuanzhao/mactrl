"""Single path authority for platform state, cache, config, Homebrew prefix and asset-link roots.

Paths handed to long-lived consumers are version-agnostic: ``stable_path`` spells installed
files through links the toolchains re-point on upgrade, and ``package_assets_dir`` names a
package's assets through ``<assets_root>/<package>`` instead of a versioned interpreter tree.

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
import re
import sys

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

ASSETS_DIR_ENV = "MACTRL_ASSETS_DIR"
ASSETS_ENTRY_POINT_GROUP = "mactrl.assets"

_DEFAULT_ASSETS_PARTS: tuple[str, ...] = (".local", "share", APP_NAME, "assets")
_UV_PYTHON_MARKER: tuple[str, ...] = (".local", "share", "uv", "python")
_PYTHON_EXE_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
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


def assets_root(
    explicit: Path | str | None = None, *, env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> Path:
    """Resolve the directory of version-agnostic links to installed package asset directories.

    Precedence: ``explicit`` > ``MACTRL_ASSETS_DIR`` > ``~/.local/share/mactrl/assets``.
    Each entry ``<root>/<package>`` is a symlink the Python toolchain re-points whenever the
    managed interpreter changes, so paths handed to long-lived consumers (tmux options,
    pane commands, wrappers) never name a versioned interpreter directory.
    """
    return _resolve_root_dir(
        explicit, env=env, override_envs=(), home=home,
        env_var=ASSETS_DIR_ENV, default_parts=_DEFAULT_ASSETS_PARTS,
    )


def package_assets_dir(
    package: str, *, explicit: Path | str | None = None, env: Mapping[str, str] | None = None,
    home: Path | str | None = None,
) -> Path:
    """Return ``<assets_root>/<package>``: the version-agnostic path of one package's assets."""
    parts = _validate_subpath(package)
    if len(parts) != 1:
        raise ValueError(f"Asset package name must be a single path segment: {package!r}")
    return assets_root(explicit, env=env, home=home) / parts[0]


def _uv_python_root_end(parts: tuple[str, ...]) -> int | None:
    """Index just past ``.local/share/uv/python`` in ``parts``, or None."""
    width = len(_UV_PYTHON_MARKER)
    for index in range(len(parts) - width + 1):
        if parts[index:index + width] == _UV_PYTHON_MARKER:
            return index + width
    return None


def in_versioned_interpreter(path: Path | str) -> bool:
    """True when ``path`` lies inside one versioned uv-managed interpreter tree (``.../uv/python/<cpython-X>/...``).

    Such paths disappear when that interpreter is uninstalled, so they must never be recorded for
    long-lived consumers; use ``stable_path`` or ``package_assets_dir`` instead.
    """
    parts = Path(path).parts
    root_end = _uv_python_root_end(parts)
    return root_end is not None and len(parts) > root_end + 1


def stable_path(path: Path | str) -> Path:
    """Return the version-agnostic spelling of an installed path, else ``path`` unchanged.

    Any path recorded for a long-lived consumer must survive interpreter and formula upgrades:

    * ``<prefix>/Cellar/<formula>/<version>/<rest>`` -> ``<prefix>/opt/<formula>/<rest>`` when it
      exists (``brew upgrade`` + ``brew cleanup`` delete versioned Cellar directories);
    * a uv-managed interpreter executable ``<home>/.local/share/uv/python/<cpython-X>/bin/python*``
      -> ``<home>/.local/bin/python3`` when that link resolves into the same uv Python root (the
      platform toolchain re-points it atomically on every interpreter switch).
    """
    source = Path(path)
    parts = source.parts
    if "Cellar" in parts:
        index = parts.index("Cellar")
        if len(parts) > index + 3:
            candidate = Path(*parts[:index], "opt", parts[index + 1], *parts[index + 3:])
            if candidate.exists():
                return candidate
    root_end = _uv_python_root_end(parts)
    if (
        root_end is not None
        and len(parts) == root_end + 3
        and parts[root_end + 1] == "bin"
        and _PYTHON_EXE_RE.fullmatch(parts[root_end + 2])
    ):
        link = Path(*parts[:root_end - len(_UV_PYTHON_MARKER)]) / ".local" / "bin" / "python3"
        uv_root = os.path.realpath(Path(*parts[:root_end])).rstrip("/") + "/"
        if link.is_symlink() and os.access(link, os.X_OK) and os.path.realpath(link).startswith(uv_root):
            return link
    return source


def stable_python() -> str:
    """The running interpreter spelled version-agnostically (see ``stable_path``); empty when unknown."""
    return str(stable_path(sys.executable)) if sys.executable else ""


__all__ = [
    "APP_NAME",
    "ASSETS_DIR_ENV",
    "ASSETS_ENTRY_POINT_GROUP",
    "BREW_PREFIX_ENV_VARS",
    "CACHE_DIR_ENV",
    "CONFIG_DIR_ENV",
    "PROFILE_ENV_VARS",
    "STATE_DIR_ENV",
    "assets_root",
    "brew_prefix",
    "cache_dir",
    "config_dir",
    "default_cache_dir_str",
    "default_state_dir_str",
    "in_versioned_interpreter",
    "package_assets_dir",
    "plugin_cache_dir",
    "plugin_state_dir",
    "profile_env_vars",
    "stable_path",
    "stable_python",
    "state_dir",
]
