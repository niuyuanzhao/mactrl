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


def _fake_uv_install(home: Path, version: str) -> Path:
    exe = home / ".local" / "share" / "uv" / "python" / f"cpython-{version}-macos-aarch64-none" / "bin" / "python3.15"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


def test_stable_path_maps_uv_interpreter_to_platform_link_across_versions(tmp_path: Path) -> None:
    from mpcore.paths import stable_path

    old = _fake_uv_install(tmp_path, "3.15.2")
    new = _fake_uv_install(tmp_path, "3.15.3")
    link = tmp_path / ".local" / "bin" / "python3"
    link.parent.mkdir(parents=True)
    link.symlink_to(new)
    # The running interpreter may be older than the link target: still recorded via the link.
    assert stable_path(old) == link
    assert stable_path(new) == link
    assert stable_path(new.parent / "python3") == link


def test_stable_path_keeps_paths_it_cannot_make_version_agnostic(tmp_path: Path) -> None:
    from mpcore.paths import stable_path

    exe = _fake_uv_install(tmp_path, "3.15.3")
    # No platform link yet.
    assert stable_path(exe) == exe
    # A link into another tree is not the platform interpreter.
    link = tmp_path / ".local" / "bin" / "python3"
    link.parent.mkdir(parents=True)
    other = tmp_path / "opt" / "python3"
    other.parent.mkdir(parents=True)
    other.write_text("")
    other.chmod(0o755)
    link.symlink_to(other)
    assert stable_path(exe) == exe
    # Files inside the versioned tree other than the interpreter are not remapped.
    site = exe.parent.parent / "lib" / "python3.15" / "site-packages" / "pkg" / "assets" / "x.conf"
    assert stable_path(site) == site
    assert stable_path(tmp_path / "elsewhere") == tmp_path / "elsewhere"


def test_stable_path_maps_existing_cellar_to_opt(tmp_path: Path) -> None:
    from mpcore.paths import stable_path

    cellar = tmp_path / "Cellar" / "mactrl" / "0.2.24" / "libexec" / "bin" / "python"
    opt = tmp_path / "opt" / "mactrl" / "libexec" / "bin" / "python"
    assert stable_path(cellar) == cellar
    opt.parent.mkdir(parents=True)
    opt.write_text("")
    assert stable_path(cellar) == opt


def test_assets_root_and_package_assets_dir_precedence(tmp_path: Path) -> None:
    from mpcore.paths import ASSETS_DIR_ENV, assets_root, package_assets_dir

    home = tmp_path / "home"
    assert assets_root(env={}, home=home) == home / ".local" / "share" / "mactrl" / "assets"
    assert assets_root(env={ASSETS_DIR_ENV: "~/links"}, home=home) == home / "links"
    assert assets_root("/explicit", env={ASSETS_DIR_ENV: "/env"}, home=home) == Path("/explicit")
    assert package_assets_dir("mpclaude", env={}, home=home) == home / ".local" / "share" / "mactrl" / "assets" / "mpclaude"
    for bad in ("", "a/b", "..", "/abs", "~x"):
        with pytest.raises(ValueError):
            package_assets_dir(bad, env={}, home=home)


def test_in_versioned_interpreter_only_inside_one_version_tree(tmp_path: Path) -> None:
    from mpcore.paths import in_versioned_interpreter

    root = tmp_path / ".local" / "share" / "uv" / "python"
    assert in_versioned_interpreter(root / "cpython-3.15.3-macos-aarch64-none" / "lib" / "python3.15" / "site-packages")
    assert in_versioned_interpreter(root / "cpython-3.15.3-macos-aarch64-none" / "bin" / "python3.15")
    assert not in_versioned_interpreter(root)
    assert not in_versioned_interpreter(root / "cpython-3.15.3-macos-aarch64-none")
    assert not in_versioned_interpreter(tmp_path / ".local" / "bin" / "python3")
    assert not in_versioned_interpreter(tmp_path / ".local" / "share" / "mactrl" / "assets" / "mpclaude")
