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

from mpcli import migrate
from mpcli.manifest import load_profile
from mpcli.plugins import DECLARED_MCP_FILE, ExternalPhaseSpec, effective_search_path, run_external_phase
from mpcore.plugin_manifest import claude_mcp_ownership_path, claude_user_config_path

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


def test_pf01_migrate_adopts_legacy_mcp_entries_and_leaves_unmatched_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PF-01: adopt matching legacy MCP entries (same basename or retired-root symlink), stay fail-closed otherwise."""
    from mpclaude import mcp as claude_mcp

    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)
    monkeypatch.delenv("MPCLAUDE_STATE_DIR", raising=False)

    legacy_repo = home / "Documents" / "LegacyCheckout"
    legacy_colab = legacy_repo / "colab" / "colab-cli-mcp"
    legacy_colab.parent.mkdir(parents=True)
    legacy_colab.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    legacy_colab.chmod(0o755)
    (user_bin / "colab-cli-mcp").symlink_to(legacy_colab)

    plugins_root = tmp_path / "plugins"
    p_canvas = _write_mcp_plugin(
        plugins_root,
        "canvas-lms-mcp",
        {"canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}}},
    )
    p_colab = _write_mcp_plugin(
        plugins_root,
        "colab-multi-mcp",
        {"colab": {"type": "stdio", "command": "colab-multi-mcp", "args": [], "env": {}}},
    )
    p_ws = _write_mcp_plugin(
        plugins_root,
        "claude-workspace",
        {
            "ConceptKnowledge": {"type": "stdio", "command": "kb-mcp-server", "args": [], "env": {}},
            "ConceptExplain": {"type": "stdio", "command": "explain-mcp-server", "args": [], "env": {}},
        },
    )

    state_dir = tmp_path / "state"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["core"],
            "console_script_retired_roots": ["{home}/Documents/LegacyCheckout"],
            "plugins": [
                {"name": "canvas-lms-mcp", "source": f"path:{p_canvas}", "module": "core"},
                {"name": "colab-multi-mcp", "source": f"path:{p_colab}", "module": "core"},
                {"name": "claude-workspace", "source": f"path:{p_ws}", "module": "core"},
            ],
        }),
        encoding="utf-8",
    )
    profile = load_profile(profile_path, export_env=False)

    claude_json = claude_user_config_path(home=home, env={"HOME": str(home)})
    claude_json.write_text(
        json.dumps({
            "mcpServers": {
                "canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}},
                "colab": {"type": "stdio", "command": "colab-cli-mcp", "args": [], "env": {}},
                "ConceptKnowledge": {"type": "stdio", "command": "/opt/old/kb-mcp-server", "args": [], "env": {}},
                # Same name, unrelated command outside retired roots -> MUST stay fail-closed.
                "ConceptExplain": {"type": "stdio", "command": "/usr/local/bin/other-explain", "args": [], "env": {}},
                # Undeclared user MCP -> MUST NOT be adopted.
                "user-manual": {"type": "http", "url": "https://user.example/mcp"},
            }
        }),
        encoding="utf-8",
    )

    ledger = claude_mcp_ownership_path(state_dir=state_dir, home=home, env={"HOME": str(home)})
    assert ledger == state_dir / "mcp-managed.json"

    # Dry-run reports the 3 eligible adoptions and performs ZERO disk writes.
    dry = migrate.migrate_legacy_state(profile, dry_run=True)
    assert dry.status == "changed", dry
    assert any("ConceptKnowledge, canvas, colab" in act for act in dry.actions), dry.actions
    assert all("ConceptExplain" not in act and "user-manual" not in act for act in dry.actions), dry.actions
    assert not ledger.exists()

    # Live run writes 0o600 mcp-managed.json with only the 3 matched entries.
    live = migrate.migrate_legacy_state(profile, dry_run=False)
    assert live.status == "changed", live
    assert ledger.is_file()
    assert stat.S_IMODE(ledger.stat().st_mode) == 0o600
    assert json.loads(ledger.read_text(encoding="utf-8")) == {"managed": ["ConceptKnowledge", "canvas", "colab"]}

    # Idempotent on rerun.
    again = migrate.migrate_legacy_state(profile, dry_run=False)
    assert not any("mcp ownership ledger" in act for act in again.actions)

    # sync_declared_servers now treats canvas/colab/ConceptKnowledge as managed, while ConceptExplain
    # remains fail-closed with an actionable migrate-legacy-state hint in both dry_run and apply modes.
    declared = {
        "canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}},
        "colab": {"type": "stdio", "command": "colab-multi-mcp", "args": [], "env": {}},
        "ConceptKnowledge": {"type": "stdio", "command": "kb-mcp-server", "args": [], "env": {}},
        "ConceptExplain": {"type": "stdio", "command": "explain-mcp-server", "args": [], "env": {}},
    }
    dry_sync = claude_mcp.sync_declared_servers(declared, home=home, ownership_path=ledger, dry_run=True)
    assert dry_sync["status"] == "failed"
    assert len(dry_sync["errors"]) == 1
    assert "ConceptExplain: existing resource is unmanaged" in dry_sync["errors"][0]
    assert "mactrl migrate-legacy-state" in dry_sync["errors"][0]
    assert "would register colab" in dry_sync["actions"]
    assert "would register ConceptKnowledge" in dry_sync["actions"]

    # Non-dry-run unmanaged collision also surfaces the actionable hint without clobbering user entry.
    apply_collision = claude_mcp.sync_declared_servers(
        {"ConceptExplain": declared["ConceptExplain"]},
        home=home,
        ownership_path=ledger,
        dry_run=False,
    )
    assert apply_collision["status"] == "failed" and apply_collision["verified"] is False
    assert any("mactrl migrate-legacy-state" in err for err in apply_collision["errors"])
    assert json.loads(claude_json.read_text(encoding="utf-8"))["mcpServers"]["ConceptExplain"]["command"] == "/usr/local/bin/other-explain"


def test_pf02_migrate_autodetects_workspace_mirrors_explain_key_and_imports_claude_supervisor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PF-02: auto-detect legacy workspace dir, mirror explain-hook.key (0o600), and import claude supervisor state."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    # Even when MACTRL_STATE_DIR points elsewhere, default_legacy_workspace_dir must still locate ~/Library/Application Support/workspace.
    monkeypatch.setenv("MACTRL_STATE_DIR", str(tmp_path / "overridden-state"))

    legacy_ws = migrate.default_legacy_workspace_dir(home=home)
    assert legacy_ws == home / "Library" / "Application Support" / "workspace"
    legacy_ws.mkdir(parents=True)

    db_path = legacy_ws / "tr.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO notes (body) VALUES ('preserved-row')")
    conn.commit()
    conn.close()
    wal_path = Path(f"{db_path}-wal")
    if wal_path.exists():
        old_ts = time.time() - 600
        os.utime(wal_path, (old_ts, old_ts))

    explain_key = legacy_ws / "explain-hook.key"
    explain_key.write_bytes(b"explain-secret-bytes\n")
    explain_key.chmod(0o600)
    (legacy_ws / "vapid.pem").write_text("-----BEGIN KEY-----\n", encoding="utf-8")

    legacy_claude = home / ".local" / "share" / "macosconfigs" / "claude"
    attested_dir = legacy_claude / "inventory-attested"
    attested_dir.mkdir(parents=True)
    attested_src = attested_dir / "2.1.337.json"
    attested_src.write_text('{"version":"2.1.337","ok":true}\n', encoding="utf-8")
    job_names_src = legacy_claude / "job-names.json"
    job_names_src.write_text('{"schema":2,"jobs":{"abc":"named"}}\n', encoding="utf-8")

    state_dir = tmp_path / "state"
    profile = make_profile(tmp_path)

    # Active-writer guard still blocks when live service is reported running and allow_live=False.
    blocked = migrate.migrate_legacy_state(profile, dry_run=True, active_check=lambda: True)
    assert blocked.status == "failed" and blocked.exit_code == 1
    assert "com.local.workspace" in blocked.message
    # Supervisor actions collected before workspace guard are still reported; zero writes occurred.
    assert any("2.1.337.json" in act for act in blocked.actions)
    assert not state_dir.exists()

    # Dry-run without explicit legacy_workspace_dir discovers everything and writes ZERO files.
    dry = migrate.migrate_legacy_state(profile, dry_run=True, active_check=lambda: False)
    assert dry.status == "changed", dry
    assert any("tr.db" in act for act in dry.actions)
    assert any("explain-hook.key" in act and "mirror" in act for act in dry.actions)
    assert any("2.1.337.json" in act for act in dry.actions)
    assert any("job-names.json" in act for act in dry.actions)
    assert not state_dir.exists()

    # Live run migrates workspace DB/files, mirrors explain-hook.key (0o600), and imports supervisor files (0o600).
    live = migrate.migrate_legacy_state(profile, dry_run=False, active_check=lambda: False)
    assert live.status == "changed", live
    migrated_db = state_dir / "workspace" / "tr.db"
    assert migrated_db.is_file()
    check_conn = sqlite3.connect(str(migrated_db))
    try:
        assert check_conn.execute("SELECT body FROM notes").fetchall() == [("preserved-row",)]
    finally:
        check_conn.close()

    mirrored_key = state_dir / "explain-hook.key"
    assert mirrored_key.is_file()
    assert mirrored_key.read_bytes() == b"explain-secret-bytes\n"
    assert stat.S_IMODE(mirrored_key.stat().st_mode) == 0o600

    migrated_attested = state_dir / "supervisor" / "inventory-attested" / "2.1.337.json"
    assert migrated_attested.is_file()
    assert stat.S_IMODE(migrated_attested.stat().st_mode) == 0o600
    assert json.loads(migrated_attested.read_text(encoding="utf-8"))["version"] == "2.1.337"

    for dst in (state_dir / "supervisor" / "job-names.json", state_dir / "job-names.json"):
        assert dst.is_file()
        assert stat.S_IMODE(dst.stat().st_mode) == 0o600
        assert json.loads(dst.read_text(encoding="utf-8"))["jobs"]["abc"] == "named"

    # Legacy source files are never deleted.
    assert attested_src.is_file() and job_names_src.is_file() and explain_key.is_file()

    # Idempotent: supervisor files and explain-hook.key mirror are not rewritten on rerun.
    rerun = migrate.migrate_legacy_state(profile, dry_run=False, active_check=lambda: False)
    assert not any("2.1.337.json" in act or "job-names.json" in act or "mirror" in act for act in rerun.actions)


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


def test_pf08_cli_migrate_legacy_state_blocks_live_workspace_via_system_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PF-08: real CLI (no injected runner obj) checks running com.local.workspace via system_runner unless --allow-live."""
    from typer.testing import CliRunner

    from mpcli.main import app

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.delenv("MACTRL_CONFIG_DIR", raising=False)

    legacy_ws = migrate.default_legacy_workspace_dir(home=home)
    legacy_ws.mkdir(parents=True)
    (legacy_ws / "exits.jsonl").write_text('{"code":0}\n', encoding="utf-8")

    state_dir = tmp_path / "state"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(tmp_path / "cache"),
        }),
        encoding="utf-8",
    )

    seen_argvs: list[list[str]] = []

    def fake_system_runner(argv, **kwargs):
        seen_argvs.append(list(argv))
        return result(argv, stdout="gui/501/com.local.workspace = {\n\tstate = running\n\tpid = 12345\n}\n")

    monkeypatch.setattr(migrate, "system_runner", fake_system_runner)

    runner = CliRunner()
    blocked = runner.invoke(
        app,
        ["migrate-legacy-state", "--profile", str(profile_path), "--dry-run", "--json"],
    )
    assert blocked.exit_code == 1, blocked.output
    blocked_doc = json.loads(blocked.output)
    assert blocked_doc["status"] == "failed"
    assert "com.local.workspace is still running" in blocked_doc["message"]
    assert seen_argvs and seen_argvs[0][:2] == ["/bin/launchctl", "print"]
    assert seen_argvs[0][2].endswith("/com.local.workspace")
    assert not state_dir.exists()

    allowed = runner.invoke(
        app,
        ["migrate-legacy-state", "--profile", str(profile_path), "--dry-run", "--allow-live", "--json"],
    )
    assert allowed.exit_code == 0, allowed.output
    allowed_doc = json.loads(allowed.output)
    assert allowed_doc["status"] == "changed"
    assert any("exits.jsonl" in act for act in allowed_doc["actions"])
    assert not state_dir.exists()

