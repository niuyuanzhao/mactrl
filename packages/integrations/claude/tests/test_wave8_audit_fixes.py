"""Tests for the 8 Wave 8 re-audit parity fixes (respawn opt-outs, tools, keys, migration, uninstall)."""

from __future__ import annotations

import json
import os
import plistlib
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mpclaude import (
    claude_setup,
    explain_hook,
    migrate_legacy,
    phases,
    services,
)
from mpclaude.select_rows import read_tool_registry


# ── Gap 1: respawn opt-outs, lsregister warning, retired subagent symlinks ──

def test_remove_url_handler_warns_and_still_deletes_when_lsregister_fails(tmp_path: Path, capsys) -> None:
    app = tmp_path / claude_setup.URL_HANDLER_APP
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleIdentifier": claude_setup.URL_HANDLER_BUNDLE_ID})
    )
    removed = claude_setup.remove_url_handler(tmp_path, lsregister="/usr/bin/false")
    assert removed == app and not app.exists()
    assert "lsregister -u failed" in capsys.readouterr().err


def test_retired_subagent_symlinks_are_cleaned_without_touching_user_files(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    agents = claude_dir / "agents"
    agents.mkdir(parents=True)
    legacy_src = tmp_path / "frozen" / "claude" / "agents"
    # Dangling retired symlink pointing into legacy claude/agents/
    retired = agents / "gpt-auditor.md"
    retired.symlink_to(legacy_src / "gpt-auditor.md")
    # Relative dangling retired symlink
    rel_retired = agents / "gpt-deep-worker.md"
    rel_retired.symlink_to(os.path.relpath(legacy_src / "gpt-deep-worker.md", agents))
    # Regular user file with the same name must stay untouched
    user_file = agents / "gpt-worker.md"
    user_file.write_text("user authored")
    # External symlink must stay untouched
    ext_target = tmp_path / "external.md"
    ext_target.write_text("external")
    ext_link = agents / "custom.md"
    ext_link.symlink_to(ext_target)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    profile = SimpleNamespace(services=[], machine=None)

    assert phases.run_subagents_phase(profile, dry_run=True)["status"] == "changed"
    assert os.path.lexists(retired) and os.path.lexists(rel_retired)

    applied = phases.run_subagents_phase(profile, dry_run=False)
    assert applied["status"] == "changed"
    assert not os.path.lexists(retired) and not os.path.lexists(rel_retired)
    assert user_file.read_text() == "user authored"
    assert ext_link.is_symlink() and ext_link.resolve() == ext_target.resolve()
    assert phases.run_subagents_phase(profile, dry_run=False)["status"] == "ok"


def test_respawn_reasserts_all_five_optouts_and_check_is_readonly(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True)
    settings_file = claude_dir / "settings.json"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    # --check must not write settings.json
    assert claude_setup.sync_respawn_optouts(settings_file=settings_file, home=home, check=True, lsregister="/usr/bin/true") == 1
    assert not settings_file.exists()

    # apply writes all five opt-outs
    assert claude_setup.sync_respawn_optouts(settings_file=settings_file, home=home, check=False, lsregister="/usr/bin/true") == 0
    doc = json.loads(settings_file.read_text())
    assert doc["env"]["DISABLE_AUTOUPDATER"] == "1"
    assert doc["env"]["CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY"] == "1"
    assert doc["env"]["DISABLE_ERROR_REPORTING"] == "1"
    assert doc["env"]["CLAUDE_CODE_DISABLE_ARTIFACT"] == "1"
    assert doc["feedbackDrafts"] == "off"
    assert doc["enableArtifact"] is False
    assert doc["disableDeepLinkRegistration"] == "disable"
    assert doc["worktree"]["bgIsolation"] == "none"
    # Second check is clean
    assert claude_setup.sync_respawn_optouts(settings_file=settings_file, home=home, check=True, lsregister="/usr/bin/true") == 0


def test_run_respawn_invokes_optouts_in_both_check_and_default_modes(tmp_path: Path, monkeypatch) -> None:
    from mpclaude import session_supervisor, session_supervisor_respawn as respawn_mod
    from mpclaude.session_supervisor_claude import ClaudeCLI

    seen: list[bool] = []
    monkeypatch.setattr(claude_setup, "sync_respawn_optouts", lambda *, check=False, **kw: seen.append(check) or 0)
    monkeypatch.setattr(respawn_mod, "attest_missing", lambda args, cli: None)
    monkeypatch.setattr(respawn_mod, "recycle_explainer", lambda url, wait: True)
    monkeypatch.setattr(session_supervisor, "controller_for", lambda args, cli, **kw: object())
    monkeypatch.setattr(session_supervisor, "pinned", lambda args, cli: cli)
    monkeypatch.setattr(session_supervisor, "cmd_check", lambda args, cli, ctrl: 0)
    monkeypatch.setattr(session_supervisor, "cmd_rollout", lambda cli, ctrl, wait, force: 0)
    monkeypatch.setattr(session_supervisor, "cmd_reanchor", lambda ctrl, wait: 0)

    cli = ClaudeCLI(tmp_path / "claude")
    args_check = SimpleNamespace(check=True, session=None, reanchor=False, wait=0.0,
                                 workspace_url="http://127.0.0.1:8850", state_dir=tmp_path)
    assert respawn_mod.run_respawn(args_check, cli) == 0
    args_run = SimpleNamespace(check=False, session=None, reanchor=False, wait=0.0,
                               workspace_url="http://127.0.0.1:8850", state_dir=tmp_path)
    assert respawn_mod.run_respawn(args_run, cli) == 0
    assert seen == [True, False]


# ── Gap 3: config-private tools file sync ──

def test_tools_file_syncs_from_integration_settings_and_parses_cleanly(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    src = tmp_path / "private" / "claude-select-tools.txt"
    src.parent.mkdir()
    src.write_text("gemini | Gemini | ~ | /opt/homebrew/bin/gemini\n"
                   "ledger | Ledger | ~/Documents/ledger | ~/.local/bin/python3 -c 'pass'\n")
    cfg = tmp_path / "private" / "integration.yaml"
    cfg.write_text("claude_select_tools_source: claude-select-tools.txt\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("MPCLAUDE_SETTINGS", str(cfg))

    profile = SimpleNamespace(services=[], machine=None)
    assert phases.run_claude_md_phase(profile, dry_run=True)["status"] == "changed"
    dest = home / ".config" / "mpclaude" / "claude-select-tools.txt"
    assert not dest.exists()
    assert phases.run_claude_md_phase(profile, dry_run=False)["status"] == "changed"
    assert dest.read_text() == src.read_text()
    assert phases.run_claude_md_phase(profile, dry_run=False)["status"] == "ok"

    tools = read_tool_registry(dest, home=str(home))
    assert [t.name for t in tools] == ["gemini", "ledger"]
    assert all(not t.is_warning for t in tools)


# ── Gap 5: explain_hook.key_path precedence ──

def test_explain_hook_key_path_precedence(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mactrl_key = home / "Library" / "Application Support" / "mactrl" / "explain-hook.key"
    legacy_platform_key = home / "Library" / "Application Support" / "macos-platform" / "explain-hook.key"
    legacy_key = home / "Library" / "Application Support" / "workspace" / "explain-hook.key"

    # Explicit EXPLAIN_HOOK_KEY_FILE wins over everything
    env = {"HOME": str(home), "WORKSPACE_CACHE_DIR": str(tmp_path / "ws"), "EXPLAIN_HOOK_KEY_FILE": str(tmp_path / "override.key")}
    assert explain_hook.key_path(env) == tmp_path / "override.key"
    # WORKSPACE_CACHE_DIR next
    assert explain_hook.key_path({"HOME": str(home), "WORKSPACE_CACHE_DIR": str(tmp_path / "ws")}) == tmp_path / "ws" / "explain-hook.key"
    # None exist: read falls back to legacy workspace, create prefers mactrl
    assert explain_hook.key_path({"HOME": str(home)}) == legacy_key
    assert explain_hook.key_path({"HOME": str(home)}, for_create=True) == mactrl_key
    # Legacy workspace exists only: both read and create keep legacy
    legacy_key.parent.mkdir(parents=True)
    legacy_key.write_text("a" * 64)
    assert explain_hook.key_path({"HOME": str(home)}) == legacy_key
    assert explain_hook.key_path({"HOME": str(home)}, for_create=True) == legacy_key
    # Legacy macos-platform key exists: beats legacy workspace
    legacy_platform_key.parent.mkdir(parents=True)
    legacy_platform_key.write_text("b" * 64)
    assert explain_hook.key_path({"HOME": str(home)}) == legacy_platform_key
    assert explain_hook.key_path({"HOME": str(home)}, for_create=True) == legacy_platform_key
    # Primary mactrl key exists: wins over macos-platform and workspace
    mactrl_key.parent.mkdir(parents=True)
    mactrl_key.write_text("c" * 64)
    assert explain_hook.key_path({"HOME": str(home)}) == mactrl_key
    assert explain_hook.key_path({"HOME": str(home)}, for_create=True) == mactrl_key


# ── Gap 6: CPA fingerprint & cpa_keys tests moved to packages/gateway/tests/test_cpa.py ──
# ── Gap 7: Colab registry validation is tested in packages/integrations/colab/tests/ ──


# ── Gap 8: migrate-legacy + undeclared uninstall_service ──

def test_migrate_legacy_is_idempotent_preserves_modes_and_never_deletes_sources(tmp_path: Path) -> None:
    home = tmp_path / "home"
    legacy_repo = tmp_path / "legacy-repo"
    # Populate all legacy sources
    (legacy_repo / "docker" / "settings").mkdir(parents=True)
    for fn in ("cpa-upstream-overrides.json", "cpa-auth-policy.json", "cpa-management.env"):
        (legacy_repo / "docker" / "settings" / fn).write_text(f"content:{fn}\n")
    (legacy_repo / "claude").mkdir(parents=True)
    (legacy_repo / "claude" / "model-baseline.json").write_text('{"models":["a"]}\n')
    sup_src = home / ".local" / "share" / "macosconfigs" / "claude"
    (sup_src / "inventory-attested").mkdir(parents=True)
    (sup_src / "inventory-attested" / "2.1.334.json").write_text('{"version":"2.1.334"}\n')
    (sup_src / "sessions").mkdir(parents=True)
    (sup_src / "sessions" / "s1.json").write_text('{"id":"1"}\n')
    ws_key = home / "Library" / "Application Support" / "workspace" / "explain-hook.key"
    ws_key.parent.mkdir(parents=True)
    ws_key.write_text("k" * 64 + "\n")

    # Dry run writes nothing
    clean_env = {"HOME": str(home)}
    dry = migrate_legacy.migrate_legacy(home=home, legacy_root=legacy_repo, dry_run=True, env=clean_env)
    assert len(dry.copied) == 7 and not (home / "Library" / "Application Support" / "mactrl").exists()

    # Real run copies all 7 items with private modes under canonical ~/Library/Application Support/mactrl
    real = migrate_legacy.migrate_legacy(home=home, legacy_root=legacy_repo, dry_run=False, env=clean_env)
    assert len(real.copied) == 7 and real.skipped_existing == ()
    mp_state = home / "Library" / "Application Support" / "mactrl"
    assert stat.S_IMODE((mp_state / "cpa" / "cpa-management.env").stat().st_mode) == 0o600
    assert stat.S_IMODE((mp_state / "supervisor" / "sessions").stat().st_mode) == 0o700
    assert (mp_state / "model-baseline.json").read_text() == '{"models":["a"]}\n'
    plat_key = mp_state / "explain-hook.key"
    assert plat_key.read_text() == "k" * 64 + "\n" and stat.S_IMODE(plat_key.stat().st_mode) == 0o600
    assert not (home / "Library" / "Application Support" / "mpclaude").exists()
    # Legacy sources are untouched
    assert ws_key.exists() and (sup_src / "sessions" / "s1.json").exists()

    # Second run is a no-op and never overwrites newer target content
    plat_key.write_text("updated-target-key\n")
    again = migrate_legacy.migrate_legacy(home=home, legacy_root=legacy_repo, dry_run=False, env=clean_env)
    assert again.copied == () and len(again.skipped_existing) == 7
    assert plat_key.read_text() == "updated-target-key\n"

    # CLI entry point works end-to-end
    assert claude_setup.main(["migrate-legacy", "--home", str(home), "--legacy-root", str(legacy_repo), "--dry-run"]) == 0


def test_migrate_legacy_consolidates_wrong_default_mpclaude_and_mpgateway_cpa_non_destructively(tmp_path: Path) -> None:
    home = tmp_path / "home"
    old_claude = home / "Library" / "Application Support" / "mpclaude"
    (old_claude / "supervisor" / "sessions").mkdir(parents=True)
    (old_claude / "supervisor" / "sessions" / "s1.json").write_text('{"ok":true}\n', encoding="utf-8")
    (old_claude / "model-baseline.json").write_text('{"models":["m1"]}\n', encoding="utf-8")
    (old_claude / "cpa").mkdir(parents=True)
    (old_claude / "cpa" / "cpa-auth-policy.json").write_text('{"policy":1}\n', encoding="utf-8")

    old_gw_cpa = home / "Library" / "Application Support" / "mpgateway" / "cpa"
    old_gw_cpa.mkdir(parents=True)
    (old_gw_cpa / "cliproxyapi-version.json").write_text('{"version":"1.0"}\n', encoding="utf-8")

    clean_env = {"HOME": str(home)}
    report = migrate_legacy.migrate_legacy(home=home, dry_run=False, env=clean_env)
    canonical = home / "Library" / "Application Support" / "mactrl"
    assert (canonical / "supervisor" / "sessions" / "s1.json").read_text(encoding="utf-8") == '{"ok":true}\n'
    assert (canonical / "model-baseline.json").read_text(encoding="utf-8") == '{"models":["m1"]}\n'
    assert (canonical / "cpa" / "cpa-auth-policy.json").read_text(encoding="utf-8") == '{"policy":1}\n'
    assert (canonical / "cpa" / "cliproxyapi-version.json").read_text(encoding="utf-8") == '{"version":"1.0"}\n'
    # Sources are never deleted
    assert (old_claude / "model-baseline.json").is_file()
    assert (old_gw_cpa / "cliproxyapi-version.json").is_file()
    assert len(report.copied) == 4

    # Re-run skips all existing targets without overwriting newer canonical data
    (canonical / "cpa" / "cliproxyapi-version.json").write_text('{"version":"2.0"}\n', encoding="utf-8")
    second = migrate_legacy.migrate_legacy(home=home, dry_run=False, env=clean_env)
    assert second.copied == ()
    assert (canonical / "cpa" / "cliproxyapi-version.json").read_text(encoding="utf-8") == '{"version":"2.0"}\n'


def test_excluded_project_cwds_covers_mactrl_cache_and_legacy_workspace(tmp_path: Path) -> None:
    from mpclaude import select_rows

    home = tmp_path / "home"
    custom_cache = tmp_path / "mactrl-cache"
    excluded = select_rows.excluded_project_cwds({"HOME": str(home), "MACTRL_CACHE_DIR": str(custom_cache)})
    assert os.path.realpath(custom_cache / "workspace" / "explain-cwd") in excluded
    assert os.path.realpath(home / "Library" / "Application Support" / "workspace" / "explain-cwd") in excluded

    default_excluded = select_rows.excluded_project_cwds({"HOME": str(home)})
    assert os.path.realpath(home / "Library" / "Caches" / "mactrl" / "workspace" / "explain-cwd") in default_excluded


def test_paths_and_migrate_legacy_honor_mactrl_state_dir(tmp_path: Path) -> None:
    from mpclaude import paths as mp_paths

    mactrl_state = tmp_path / "mactrl-state"
    explicit_state = tmp_path / "mpclaude-explicit"
    assert mp_paths.state_dir({"MACTRL_STATE_DIR": str(mactrl_state)}) == mactrl_state
    assert mp_paths.state_dir({
        "MACTRL_STATE_DIR": str(mactrl_state),
        "MPCLAUDE_STATE_DIR": str(explicit_state),
    }) == explicit_state

    home = tmp_path / "home"
    legacy_repo = tmp_path / "legacy"
    (legacy_repo / "docker" / "settings").mkdir(parents=True)
    (legacy_repo / "docker" / "settings" / "cpa-management.env").write_text("KEY=1\n", encoding="utf-8")
    (legacy_repo / "claude").mkdir(parents=True)
    (legacy_repo / "claude" / "model-baseline.json").write_text('{"models":["x"]}\n', encoding="utf-8")

    report = migrate_legacy.migrate_legacy(
        home=home,
        legacy_root=legacy_repo,
        dry_run=False,
        env={"HOME": str(home), "MACTRL_STATE_DIR": str(mactrl_state)},
    )
    assert len(report.copied) == 2
    assert (mactrl_state / "cpa" / "cpa-management.env").read_text(encoding="utf-8") == "KEY=1\n"
    assert (mactrl_state / "model-baseline.json").read_text(encoding="utf-8") == '{"models":["x"]}\n'
    assert not (home / "Library" / "Application Support" / "mpclaude").exists()


def test_uninstall_service_works_even_when_removed_from_profile_services(tmp_path: Path) -> None:
    from test_claude_phases import _FakeLaunchctl

    fake = _FakeLaunchctl()
    agents = tmp_path / "agents"
    agents.mkdir()
    plist = agents / "org.macos-platform.cpa-overrides.plist"
    plist.write_bytes(plistlib.dumps({
        "Label": "org.macos-platform.cpa-overrides",
        "ProgramArguments": ["/usr/bin/true"],
        "KeepAlive": False,
        "RunAtLoad": True,
    }))
    fake.jobs[f"gui/{os.getuid()}/org.macos-platform.cpa-overrides"] = ["/usr/bin/true"]

    # Profile no longer declares cpa-overrides at all
    empty_profile = SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        enabled_modules=[],
        service_modules={},
        services=[],
    )
    status, msg = services.uninstall_service(empty_profile, "cpa-overrides", runner=fake, plist_dir=agents)
    assert status == "changed" and "org.macos-platform.cpa-overrides" in msg
    assert not plist.exists()
    assert f"gui/{os.getuid()}/org.macos-platform.cpa-overrides" not in fake.jobs
    # Uninstalling again is an idempotent ok
    status2, _ = services.uninstall_service(empty_profile, "cpa-overrides", runner=fake, plist_dir=agents)
    assert status2 == "ok"


def test_uninstall_service_fallback_never_picks_system_launchdaemons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-02: profile containing only system daemons [tailscaled, sshd] must never resolve /Library/LaunchDaemons."""
    from mpcore.launchd import ServiceSpec
    from test_claude_phases import _FakeLaunchctl

    fake_home = tmp_path / "home"
    user_agents = fake_home / "Library" / "LaunchAgents"
    user_agents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    plist = user_agents / "org.macos-platform.yolonot-keep-approvals.plist"
    plist.write_bytes(plistlib.dumps({
        "Label": "org.macos-platform.yolonot-keep-approvals",
        "ProgramArguments": ["/usr/bin/true"],
        "KeepAlive": False,
        "RunAtLoad": True,
    }))
    fake = _FakeLaunchctl()
    fake.jobs[f"gui/{os.getuid()}/org.macos-platform.yolonot-keep-approvals"] = ["/usr/bin/true"]

    system_only_profile = SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        enabled_modules=[],
        service_modules={},
        services=[
            ServiceSpec(
                label="org.macos-platform.tailscaled",
                domain="system",
                program_arguments=["/opt/homebrew/bin/tailscaled"],
                plist_dir="/Library/LaunchDaemons",
            ),
            ServiceSpec(
                label="org.macos-platform.sshd",
                domain="system",
                program_arguments=["/usr/sbin/sshd", "-i"],
                plist_dir="/Library/LaunchDaemons",
            ),
        ],
    )
    assert services._fallback_plist_dir(system_only_profile, None) == user_agents.resolve()
    status, msg = services.uninstall_service(system_only_profile, "yolonot-keep-approvals", runner=fake)
    assert status == "changed" and "org.macos-platform.yolonot-keep-approvals" in msg
    assert not plist.exists()
    assert f"gui/{os.getuid()}/org.macos-platform.yolonot-keep-approvals" not in fake.jobs

