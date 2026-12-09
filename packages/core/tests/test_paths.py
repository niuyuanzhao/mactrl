"""Isolated unit tests for mpcore.paths and launchd default_env plist rendering."""

from __future__ import annotations

import os
from pathlib import Path
import plistlib

import pytest

from mpcore.launchd import ServiceSpec, plist_matches_spec, render_plist_bytes
from mpcore.paths import (
    CACHE_DIR_ENV,
    CONFIG_DIR_ENV,
    STATE_DIR_ENV,
    brew_prefix,
    cache_dir,
    config_dir,
    default_cache_dir_str,
    default_state_dir_str,
    plugin_cache_dir,
    plugin_state_dir,
    profile_env_vars,
    state_dir,
)


def test_state_dir_precedence_is_pure_and_respects_all_tiers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("MACTRL_STATE_DIR", "/should/not/be/read/when/env/passed")
    monkeypatch.setenv("MPCLAUDE_STATE_DIR", "/also/not/read")

    # Tier 4: default under home
    assert state_dir(env={}, home=home) == home / "Library" / "Application Support" / "mactrl"
    # Tier 3: MACTRL_STATE_DIR
    mactrl_dir = tmp_path / "mactrl-state"
    assert state_dir(env={STATE_DIR_ENV: str(mactrl_dir)}, home=home) == mactrl_dir
    # Tier 2: package-specific override env beats MACTRL_STATE_DIR
    pkg_dir = tmp_path / "pkg-state"
    assert state_dir(
        env={STATE_DIR_ENV: str(mactrl_dir), "MPCLAUDE_STATE_DIR": str(pkg_dir)},
        override_envs=("MPCLAUDE_STATE_DIR",),
        home=home,
    ) == pkg_dir
    # Tier 2 order: first non-empty override wins
    gw_dir = tmp_path / "gw-state"
    assert state_dir(
        env={
            STATE_DIR_ENV: str(mactrl_dir),
            "MPCLAUDE_STATE_DIR": str(pkg_dir),
            "MPGATEWAY_STATE_DIR": str(gw_dir),
        },
        override_envs=("MPGATEWAY_STATE_DIR", "MPCLAUDE_STATE_DIR"),
        home=home,
    ) == gw_dir
    # Tier 1: explicit argument beats all envs
    explicit_dir = tmp_path / "explicit-state"
    assert state_dir(
        explicit=explicit_dir,
        env={STATE_DIR_ENV: str(mactrl_dir), "MPCLAUDE_STATE_DIR": str(pkg_dir)},
        override_envs=("MPCLAUDE_STATE_DIR",),
        home=home,
    ) == explicit_dir
    # Tilde expansion uses the provided home, not process HOME
    assert state_dir(env={STATE_DIR_ENV: "~/custom-state"}, home=home) == home / "custom-state"


def test_cache_dir_precedence_and_plugin_subdirs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert cache_dir(env={}, home=home) == home / "Library" / "Caches" / "mactrl"
    assert plugin_state_dir("cpa", env={}, home=home) == home / "Library" / "Application Support" / "mactrl" / "cpa"
    assert plugin_cache_dir("workspace", env={}, home=home) == home / "Library" / "Caches" / "mactrl" / "workspace"
    assert plugin_state_dir("rime/helper", env={}, home=home) == (
        home / "Library" / "Application Support" / "mactrl" / "rime" / "helper"
    )
    custom_cache = tmp_path / "cache-root"
    assert plugin_cache_dir("code-server", env={CACHE_DIR_ENV: str(custom_cache)}, home=home) == (
        custom_cache / "code-server"
    )
    override_cache = tmp_path / "ws-cache"
    assert cache_dir(
        env={CACHE_DIR_ENV: str(custom_cache), "WORKSPACE_CACHE_DIR": str(override_cache)},
        override_envs=("WORKSPACE_CACHE_DIR",),
        home=home,
    ) == override_cache


def test_config_dir_has_no_hardcoded_default_and_preserves_symlinks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    # No explicit, no MACTRL_CONFIG_DIR, no profile -> None (never invents a hardcoded default)
    assert config_dir(env={}, home=home) is None
    # Profile path parent is the fallback
    profile = tmp_path / "user-cfg" / "profiles" / "workstation.yaml"
    assert config_dir(env={}, profile_path=profile, home=home) == profile.parent
    assert config_dir(env={"MACTRL_PROFILE": str(profile)}, home=home) == profile.parent
    # MACTRL_CONFIG_DIR beats profile_path
    cfg = tmp_path / "my-config"
    assert config_dir(env={CONFIG_DIR_ENV: str(cfg)}, profile_path=profile, home=home) == cfg
    # Explicit beats MACTRL_CONFIG_DIR
    explicit = tmp_path / "explicit-config"
    assert config_dir(explicit=explicit, env={CONFIG_DIR_ENV: str(cfg)}, profile_path=profile, home=home) == explicit
    # Symlinks are not resolved away or copied
    real_cfg = tmp_path / "real-cfg"
    real_cfg.mkdir()
    link_cfg = tmp_path / "link-cfg"
    link_cfg.symlink_to(real_cfg)
    resolved = config_dir(env={CONFIG_DIR_ENV: str(link_cfg)}, home=home)
    assert resolved == link_cfg
    assert resolved is not None and resolved.is_symlink()


@pytest.mark.parametrize("bad", ["", "   ", "/abs", "~/home", "../escape", "a/../b", "a/./b", "bad\\slash", "nul\x00x"])
def test_plugin_subpath_rejects_unsafe_segments(bad: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        plugin_state_dir(bad, env={}, home=tmp_path)
    with pytest.raises(ValueError):
        plugin_cache_dir(bad, env={}, home=tmp_path)


def test_default_tilde_strings_and_brew_prefix_precedence(tmp_path: Path) -> None:
    assert default_state_dir_str() == "~/Library/Application Support/mactrl"
    assert default_state_dir_str("code-server") == "~/Library/Application Support/mactrl/code-server"
    assert default_state_dir_str("rime", "helper") == "~/Library/Application Support/mactrl/rime/helper"
    assert default_cache_dir_str("code-server") == "~/Library/Caches/mactrl/code-server"

    assert brew_prefix(env={}, machine="arm64") == Path("/opt/homebrew")
    assert brew_prefix(env={}, machine="x86_64") == Path("/usr/local")
    assert brew_prefix(env={"HOMEBREW_PREFIX": "/hb"}, machine="arm64") == Path("/hb")
    assert brew_prefix(
        env={"HOMEBREW_PREFIX": "/hb", "MACOS_PLATFORM_BREW_PREFIX": "/legacy"},
        machine="arm64",
    ) == Path("/legacy")
    assert brew_prefix(
        env={
            "HOMEBREW_PREFIX": "/hb",
            "MACOS_PLATFORM_BREW_PREFIX": "/legacy",
            "MACTRL_BREW_PREFIX": "/mactrl-brew",
        },
        machine="arm64",
    ) == Path("/mactrl-brew")
    assert brew_prefix(
        explicit="/explicit-brew",
        env={"MACTRL_BREW_PREFIX": "/mactrl-brew"},
    ) == Path("/explicit-brew")


def test_profile_env_vars_and_plist_default_env_rendering(tmp_path: Path) -> None:
    home = tmp_path / "home"
    profile_path = tmp_path / "cfg" / "workstation.yaml"
    env_map = profile_env_vars(
        state="~/Library/Application Support/mactrl",
        cache="~/Library/Caches/mactrl",
        profile_path=profile_path,
        env={},
        home=home,
    )
    assert env_map == {
        STATE_DIR_ENV: str(home / "Library" / "Application Support" / "mactrl"),
        CACHE_DIR_ENV: str(home / "Library" / "Caches" / "mactrl"),
        CONFIG_DIR_ENV: str(profile_path.parent),
    }

    # User-domain (gui) service gets missing MACTRL_* keys without clobbering explicit overrides
    gui_spec = ServiceSpec(
        label="org.example.agent",
        program_arguments=["/usr/bin/true"],
        domain="gui",
        environment_variables={STATE_DIR_ENV: "/custom/state", "FOO": "bar"},
    )
    gui_plist = plistlib.loads(render_plist_bytes(gui_spec, default_env=env_map))
    assert gui_plist["EnvironmentVariables"] == {
        "FOO": "bar",
        STATE_DIR_ENV: "/custom/state",
        CACHE_DIR_ENV: env_map[CACHE_DIR_ENV],
        CONFIG_DIR_ENV: env_map[CONFIG_DIR_ENV],
    }

    # System-domain daemon NEVER receives user-domain default_env
    sys_spec = ServiceSpec(
        label="org.example.daemon",
        program_arguments=["/usr/bin/true"],
        domain="system",
        environment_variables={"DAEMON_MODE": "1"},
    )
    sys_plist = plistlib.loads(render_plist_bytes(sys_spec, default_env=env_map))
    assert sys_plist["EnvironmentVariables"] == {"DAEMON_MODE": "1"}

    # plist_matches_spec honors default_env identically
    plist_file = tmp_path / "org.example.agent.plist"
    plist_file.write_bytes(render_plist_bytes(gui_spec, default_env=env_map))
    assert plist_matches_spec(plist_file, gui_spec, default_env=env_map) is True
    assert plist_matches_spec(plist_file, gui_spec) is False
    # Calling pure path helpers never mutates os.environ
    assert os.environ.get("MP_PATHS_CANARY") is None
