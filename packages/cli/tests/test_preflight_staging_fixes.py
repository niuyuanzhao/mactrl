"""Regression tests for Pre-Flight Staging fixes PF-01, PF-02, PF-04, and PF-06."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time

import pytest
import yaml

from mpcli.manifest import load_profile
from mpcli.plugins import DECLARED_MCP_FILE, ExternalPhaseSpec, effective_search_path, run_external_phase

from machine_fakes import FakeRunner, make_profile, result


def _write_mcp_plugin(root: Path, name: str, mcp_servers: dict[str, dict]) -> Path:
    plug = root / name
    plug.mkdir(parents=True, exist_ok=True)
    (plug / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 2,
            "name": name,
            "mcp_servers": mcp_servers,
        }),
        encoding="utf-8",
    )
    return plug


def test_pf04_external_phase_dry_run_writes_zero_files_to_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PF-04: dry_run=True writes declared MCP JSON to a private temp file and unlinks it, never touching state_dir."""
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    fake_bin = bin_dir / "fake-mcp-sync"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))

    plug = _write_mcp_plugin(
        tmp_path / "plugins",
        "demo-mcp",
        {"demo": {"type": "stdio", "command": "demo-mcp", "args": [], "env": {}}},
    )
    state_dir = tmp_path / "fresh-state"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["core"],
            "plugins": [{"name": "demo-mcp", "source": f"path:{plug}", "module": "core"}],
        }),
        encoding="utf-8",
    )
    profile = load_profile(profile_path, export_env=False)
    phase = ExternalPhaseSpec(
        name="claude-mcp",
        argv=["fake-mcp-sync", "sync"],
        when_installed="fake-mcp-sync",
        dry_run_args=["--dry-run"],
        json_args=["--json"],
    )

    seen_path: list[Path] = []
    seen_mode: list[int] = []
    seen_data: list[dict] = []

    def inspect_env(argv, ctx):
        mcp_path = Path(ctx["env"]["MACTRL_DECLARED_MCP_JSON"])
        seen_path.append(mcp_path)
        seen_mode.append(stat.S_IMODE(mcp_path.stat().st_mode))
        seen_data.append(json.loads(mcp_path.read_text(encoding="utf-8")))
        return result(argv, stdout='{"status":"ok","actions":[]}')

    fake = FakeRunner(strict=True).on("fake-mcp-sync", reply=inspect_env)
    res_dry = run_external_phase(phase, profile, dry_run=True, runner=fake)
    assert res_dry.status == "ok", res_dry
    assert len(seen_path) == 1
    assert not seen_path[0].is_relative_to(state_dir)
    assert seen_mode == [0o600]
    assert set(seen_data[0]) == {"demo"}
    # Temp file is cleaned up immediately after subprocess exit, and state_dir remains untouched.
    assert not seen_path[0].exists()
    assert not state_dir.exists()

    # Non-dry-run persists DECLARED_MCP_FILE inside state_dir with 0o600.
    seen_path.clear()
    res_live = run_external_phase(phase, profile, dry_run=False, runner=fake)
    assert res_live.status == "ok", res_live
    persisted = state_dir / DECLARED_MCP_FILE
    assert seen_path == [persisted]
    assert persisted.is_file() and stat.S_IMODE(persisted.stat().st_mode) == 0o600


def test_pf06_effective_search_path_prioritizes_active_venv_and_mactrl_local_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PF-06: MACTRL_LOCAL_BIN > active non-system interpreter bin > ~/.local/bin > brew > caller PATH."""
    home = tmp_path / "home"
    home_local_bin = home / ".local" / "bin"
    home_local_bin.mkdir(parents=True)
    venv_bin = tmp_path / "stage-venv" / "bin"
    venv_bin.mkdir(parents=True)
    override_bin = tmp_path / "override-bin"
    override_bin.mkdir(parents=True)
    brew_prefix = tmp_path / "brew"
    (brew_prefix / "bin").mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_BREW_PREFIX", str(brew_prefix))
    monkeypatch.delenv("MACTRL_LOCAL_BIN", raising=False)
    monkeypatch.setattr(sys, "executable", str(venv_bin / "python3"))

    parts = effective_search_path("/custom/caller/bin").split(os.pathsep)
    assert parts.index(str(venv_bin)) < parts.index(str(home_local_bin))
    assert parts.index(str(home_local_bin)) < parts.index(str(brew_prefix / "bin"))
    assert parts[-1] == "/custom/caller/bin"

    # MACTRL_LOCAL_BIN overrides even the active interpreter bin.
    monkeypatch.setenv("MACTRL_LOCAL_BIN", str(override_bin))
    parts_override = effective_search_path("").split(os.pathsep)
    assert parts_override[0] == str(override_bin)
    assert parts_override.index(str(override_bin)) < parts_override.index(str(venv_bin))
    monkeypatch.delenv("MACTRL_LOCAL_BIN", raising=False)

    # System directories are never promoted ahead of ~/.local/bin.
    monkeypatch.setattr(sys, "executable", "/usr/bin/python3")
    parts_sys = effective_search_path("").split(os.pathsep)
    assert parts_sys[0] == str(home_local_bin)

    # A foreign ~/.local/... interpreter (e.g. host uv python during isolated HOME tests) never shadows home_local_bin.
    foreign_uv_bin = tmp_path / "other-user" / ".local" / "share" / "uv" / "python" / "cpython" / "bin"
    foreign_uv_bin.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(foreign_uv_bin / "python3"))
    parts_foreign = effective_search_path("").split(os.pathsep)
    assert str(foreign_uv_bin) not in parts_foreign
    assert parts_foreign[0] == str(home_local_bin)

