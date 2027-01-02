"""macctl phases and legacy commands for the Claude, Colab and Canvas integrations (isolated)."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mpclaude import commands, phases
from test_claude_mcp_cli import FAKE_CLAUDE

V8 = """config-version: 8
access:
  api-keys:
    - "client-key-1"
api-keys:
    openai-compatibility:
        - name: "oc"
          prefix: "opencode"
          base-url: "https://example.invalid/oc"
          keys:
            - api-key: "oc-secret"
"""


@pytest.fixture
def machine(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(FAKE_CLAUDE.format(python=sys.executable))
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "calls.log").write_text("")
    global_md = tmp_path / "private" / "global-CLAUDE.md"
    global_md.parent.mkdir()
    global_md.write_text("# rules\n")
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(V8)
    settings = tmp_path / "private" / "claude-integration.yaml"
    settings.write_text(
        "global_claude_md: global-CLAUDE.md\nlegacy_block_names: [OldRepo]\n"
        f"yolonot_data_root: {tmp_path / 'data'}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.log"))
    monkeypatch.setenv("MPCLAUDE_SETTINGS", str(settings))
    monkeypatch.setenv("MPCLAUDE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CANVAS_API_CONFIG_DIR", str(tmp_path / "canvas-store"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("COLAB_ACCOUNTS_FILE", raising=False)
    monkeypatch.delenv("EXPLAIN_HOOK_KEY_FILE", raising=False)
    monkeypatch.delenv("WORKSPACE_CACHE_DIR", raising=False)
    return SimpleNamespace(home=home, conf=conf, global_md=global_md, tmp=tmp_path,
                           profile=SimpleNamespace(services=[], machine=None))


def _settings_doc(machine) -> dict:
    return json.loads((machine.home / ".claude" / "settings.json").read_text())


def test_settings_phases_dry_run_then_apply_then_idempotent(machine):
    assert phases.run_kill_guard_phase(machine.profile, dry_run=True)["status"] == "changed"
    assert not (machine.home / ".claude" / "settings.json").exists()
    assert phases.run_kill_guard_phase(machine.profile, dry_run=False)["status"] == "changed"
    assert phases.run_kill_guard_phase(machine.profile, dry_run=False)["status"] == "ok"
    assert phases.run_subagents_phase(machine.profile, dry_run=False)["status"] == "changed"
    assert phases.run_artifact_optout_phase(machine.profile, dry_run=False)["status"] == "changed"
    doc = _settings_doc(machine)
    assert doc["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "subagent" and doc["enableArtifact"] is False
    assert phases.run_knowledge_phase(machine.profile, dry_run=False)["status"] == "skipped"


def test_knowledge_phase_checks_declaration_creates_vault_and_pins(machine, monkeypatch):
    from mpclaude import knowledge_location
    from mpcore.process import ProcessResult

    vault = machine.tmp / "KnowledgeVault"
    bundle = machine.tmp / "private" / "bundle-settings.yaml"
    bundle.write_text(f"knowledge:\n  vault_dir: {machine.tmp / 'Elsewhere'}\n")
    settings = machine.tmp / "private" / "claude-integration.yaml"
    settings.write_text(settings.read_text() + f"knowledge_vault: {vault}\nworkspace_bundle_settings: bundle-settings.yaml\n")
    pins: dict[str, str] = {}

    def runner(argv, **kwargs):
        if argv[:2] == ["/usr/bin/xattr", "-p"]:
            value = pins.get(argv[-1])
            return ProcessResult(argv=list(argv), returncode=0 if value else 1, stdout=(value or "").encode(),
                                 stderr=b"", timed_out=False, duration_ms=0.0)
        if argv[:2] == ["/usr/bin/xattr", "-w"]:
            pins[argv[-1]] = argv[-2]
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)

    real = knowledge_location.sync_vault_location
    monkeypatch.setattr(knowledge_location, "sync_vault_location",
                        lambda *a, **k: real(*a, **{**k, "runner": runner}))
    mismatch = phases.run_knowledge_phase(machine.profile, dry_run=False)
    assert mismatch["status"] == "failed" and "knowledge.vault_dir" in mismatch["message"]
    assert (vault / "Vault").is_dir() and pins[str(vault)] == "1"
    bundle.write_text(f"knowledge:\n  vault_dir: {vault}\n")
    assert phases.run_knowledge_phase(machine.profile, dry_run=True)["status"] == "ok"
    assert commands.macctl_command(machine.profile, "claude-knowledge", ["--check"]) == 0


def test_claude_md_and_mcp_phases(machine):
    md = machine.home / ".claude" / "CLAUDE.md"
    md.write_text("# >>> OldRepo >>>\n@/old\n# <<< OldRepo <<<\nmine\n")
    assert phases.run_claude_md_phase(machine.profile, dry_run=True)["status"] == "changed"
    assert phases.run_claude_md_phase(machine.profile, dry_run=False)["status"] == "changed"
    assert md.read_text().startswith(f"# >>> macos-platform >>>\n@{machine.global_md}\n")
    assert phases.run_claude_md_phase(machine.profile, dry_run=False)["status"] == "ok"
    assert phases.run_mcp_phase(machine.profile, dry_run=True)["status"] == "changed"
    assert phases.run_mcp_phase(machine.profile, dry_run=False)["status"] == "ok"
    registry = json.loads((machine.home / ".claude.json").read_text())["mcpServers"]
    assert set(registry) == {"colab", "canvas", "ConceptKnowledge", "ConceptExplain", "compute", "webui"}
    assert phases.run_mcp_phase(machine.profile, dry_run=True)["status"] == "ok"


def test_audit_probes_and_wrapper_manifest(machine, capsys):
    from mpclaude import claude_setup, manifest

    assert phases.run_model_drift_check(machine.profile, dry_run=False)["status"] == "skipped"
    assert phases.run_keybindings_check(machine.profile, dry_run=False)["status"] == "ok"
    assert phases.run_client_phase(machine.profile, dry_run=True)["status"] == "ok"

    wm = manifest.wrapper_manifest()
    assert wm["schema_version"] == 1 and wm["name"] == "claude" and wm["package"] == "mpclaude"
    assert commands.macctl_command(machine.profile, "--wrapper-manifest", []) == 0
    assert json.loads(capsys.readouterr().out) == wm
    assert claude_setup.main(["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out) == wm


def test_legacy_commands_map_to_the_same_engines(machine, capsys):
    assert commands.macctl_command(machine.profile, "claude-notify", []) == 0
    assert "Notification" in _settings_doc(machine)["hooks"]
    assert commands.macctl_command(machine.profile, "claude-notify", ["uninstall"]) == 0
    assert "Notification" not in _settings_doc(machine).get("hooks", {})
    assert commands.macctl_command(machine.profile, "claude-request-timeout", ["--check"]) == 1
    assert commands.macctl_command(machine.profile, "claude-md", ["--check"]) == 1
    sessions = machine.tmp / "data" / "gw" / ".yolonot" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "x.denied").write_text("cmd\n")
    assert commands.macctl_command(machine.profile, "yolonot", ["--json"]) == 0 and not (sessions / "x.denied").exists()
    assert commands.macctl_command(machine.profile, "yolonot", ["install"]) == 2
    assert commands.macctl_command(machine.profile, "no-such-command", []) == 2
    capsys.readouterr()


def test_external_fragment_reconciliation_without_importing_external_packages(machine, capsys):
    from mpclaude.claude_profile import SetupContext, declarations, default_bin_dir
    from mpclaude.settings import SettingsReconciler

    frag = {
        "owner": "ext-tool",
        "title": "External managed tool",
        "hooks": {"PreToolUse": {"matcher": "Bash", "command": "ext-guard-hook", "timeout": 10.0}},
        "markers": ["ext-guard-hook"],
        "permissions": {"allow": ["mcp__ext__read"], "ask": ["mcp__ext__write"]},
    }
    ctx = SetupContext(bin_dir=default_bin_dir(), external_fragments=(frag,))
    settings_file = machine.home / ".claude" / "settings.json"
    reconciler = SettingsReconciler(settings_file, declarations(ctx, only=("ext-tool",)))
    assert reconciler.apply(check=True).changed is True
    assert reconciler.apply().written is True
    doc = _settings_doc(machine)
    assert doc["permissions"]["allow"] == ["mcp__ext__read"]
    assert doc["permissions"]["ask"] == ["mcp__ext__write"]
    assert doc["hooks"]["PreToolUse"][0]["matcher"] == "Bash"
    assert reconciler.remove().written is True
    assert "hooks" not in _settings_doc(machine)
    capsys.readouterr()


def test_default_bin_dir_falls_back_to_local_bin(tmp_path: Path, monkeypatch) -> None:
    from mpclaude import claude_profile

    fake_home = tmp_path / "fresh-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    assert claude_profile.default_bin_dir() == fake_home / ".local" / "bin"


def test_mpclaude_setup_honors_integration_yaml_and_syncs_tools_in_claude_md(tmp_path: Path, monkeypatch, capsys) -> None:
    from mpclaude import claude_setup

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    cfg_dir = tmp_path / "private"
    cfg_dir.mkdir()
    global_md = cfg_dir / "global-CLAUDE.md"
    global_md.write_text("# global instructions\n", encoding="utf-8")
    tools_src = cfg_dir / "claude-select-tools.txt"
    tools_src.write_text("tool1 | Tool One | ~ | /usr/bin/true\n", encoding="utf-8")
    integration = cfg_dir / "integration.yaml"
    integration.write_text(
        "claude_md_source: global-CLAUDE.md\n"
        "select_tools_source: claude-select-tools.txt\n"
        "legacy_block_names: [MacOSConfigs]\n"
        "workspace_url: http://127.0.0.1:9850\n"
        "gateway_url: http://127.0.0.1:9923\n"
        "legacy_marker:\n"
        "  - notify=/legacy/notify-endpoint\n"
        "knowledge_vault: '{home}/Documents/VaultTest'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("MPCLAUDE_SETTINGS", str(integration))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    # claude-md syncs both CLAUDE.md and claude-select-tools.txt
    assert claude_setup.main(["claude-md", "--source", str(global_md)]) == 0
    assert (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8").startswith(
        f"# >>> macos-platform >>>\n@{global_md}\n"
    )
    tools_dest = home / ".config" / "mpclaude" / "claude-select-tools.txt"
    assert tools_dest.read_text(encoding="utf-8") == tools_src.read_text(encoding="utf-8")
    assert claude_setup.main(["claude-md", "--source", str(global_md), "--check"]) == 0

    # manage <owner> honors workspace_url/gateway_url/legacy_marker from MPCLAUDE_SETTINGS and supports uninstall
    settings_path = home / ".claude" / "settings.json"
    assert claude_setup.main(["manage", "notify", "--settings", str(settings_path), "--check"]) == 1
    assert claude_setup.main(["manage", "notify", "--settings", str(settings_path)]) == 0
    doc = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "http://127.0.0.1:9850/api/push/notify" in doc["hooks"]["Notification"][0]["hooks"][0]["command"]
    assert claude_setup.main(["manage", "notify", "status", "--settings", str(settings_path)]) == 0
    assert claude_setup.main(["manage", "notify", "uninstall", "--settings", str(settings_path)]) == 0
    assert "hooks" not in json.loads(settings_path.read_text(encoding="utf-8"))

    # knowledge subcommand honors integration.yaml + {home} placeholder
    assert claude_setup.main(["knowledge", "--dry-run", "--json"]) == 0
    out_lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    know_payload = json.loads(out_lines[-1])
    assert know_payload["status"] == "changed"
    assert any("VaultTest" in act for act in know_payload["actions"])


def test_mpclaude_setup_yolonot_and_mcp_sync_and_audit_json(machine, tmp_path: Path, capsys) -> None:
    from mpclaude import claude_audit, claude_setup, manifest, mcp

    # yolonot run prunes .denied markers using MPCLAUDE_SETTINGS yolonot_data_root
    sessions = machine.tmp / "data" / "gw" / ".yolonot" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "d1.denied").write_text("rm\n", encoding="utf-8")
    (sessions / "a1.approved").write_text("ls\n", encoding="utf-8")
    assert claude_setup.main(["yolonot", "run", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["removed_count"] == 1 and res["preserved_approved"] == 1
    assert not (sessions / "d1.denied").exists() and (sessions / "a1.approved").exists()

    # yolonot dry-run install/status works without touching ~/Library/LaunchAgents
    plist_dir = tmp_path / "agents"
    assert claude_setup.main(["yolonot", "install", "--dry-run", "--json", "--plist-dir", str(plist_dir)]) == 0
    y_dry = json.loads(capsys.readouterr().out)
    assert y_dry["status"] == "changed"
    assert not plist_dir.exists()

    # mpclaude-mcp sync --dry-run --json and real sync --json
    assert mcp.main(["sync", "--dry-run", "--json"]) == 0
    dry_mcp = json.loads(capsys.readouterr().out)
    assert dry_mcp["status"] == "changed"
    assert mcp.main(["sync", "--json"]) == 0
    real_mcp = json.loads(capsys.readouterr().out)
    assert real_mcp["status"] in ("ok", "changed")
    assert mcp.main(["--dry-run", "--json"]) == 0
    clean_mcp = json.loads(capsys.readouterr().out)
    assert clean_mcp["status"] == "ok"

    # mpclaude-audit model-drift --json and keybindings --json
    assert claude_audit.main(["model-drift", "--json"]) == 0
    drift_out = json.loads(capsys.readouterr().out)
    assert drift_out["status"] == "skipped"
    assert claude_audit.main(["keybindings", "--json"]) == 0
    kb_out = json.loads(capsys.readouterr().out)
    assert kb_out["status"] == "ok"

    # Verify manifest phases and commands match the contract
    wm = manifest.wrapper_manifest()
    phases_by_name = {p["name"]: p for p in wm["phases"]}
    assert phases_by_name["claude-mcp"]["argv"] == ["mpclaude-mcp", "sync"]
    assert phases_by_name["claude-mcp"]["dry_run_args"] == ["--dry-run"]
    assert phases_by_name["claude-knowledge"]["argv"] == ["mpclaude-setup", "knowledge"]
    assert phases_by_name["model-drift"]["argv"] == ["mpclaude-audit", "model-drift"]
    assert phases_by_name["model-drift"]["dry_run_args"] == ["--dry-run"]
    assert phases_by_name["model-drift"]["env"]["MACTRL_STATE_DIR"] == "{state_dir}"
    assert phases_by_name["claude-keybindings"]["argv"] == ["mpclaude-audit", "keybindings"]
    assert phases_by_name["claude-client"]["after"] == ["services", "cpa-session"]
    assert phases_by_name["claude-client"]["before"] == ["cpa-fingerprint", "restart-stale"]
    assert phases_by_name["claude-client-retry"]["after"] == ["claude-client", "cpa-fingerprint"]
    assert phases_by_name["claude-client-retry"]["before"] == ["cpa-sweep-leftovers", "restart-stale"]
    assert phases_by_name["claude-client-retry"]["argv"] == ["claude-session-supervisor", "respawn", "--retry-only"]
    assert wm["commands"]["claude-mcp"]["argv"] == ["mpclaude-mcp"]
    assert wm["commands"]["claude-notify"]["argv"] == ["mpclaude-setup", "manage", "notify"]
    assert wm["commands"]["claude-kill-guard"]["argv"] == ["mpclaude-setup", "manage", "kill-guard"]
    assert wm["commands"]["yolonot"]["argv"] == ["mpclaude-setup", "yolonot"]


def test_respawn_retry_flag_and_retry_only_behavior(tmp_path: Path, monkeypatch, capsys) -> None:
    from mpclaude import claude_setup, session_supervisor, session_supervisor_respawn as respawn_mod
    from mpclaude.session_supervisor_claude import ClaudeCLI

    calls: list[str] = []
    rollout_rc = {"value": 1}
    monkeypatch.setattr(claude_setup, "sync_respawn_optouts", lambda *, check=False, **kw: 0)
    monkeypatch.setattr(respawn_mod, "attest_missing", lambda args, cli: None)
    monkeypatch.setattr(respawn_mod, "recycle_explainer", lambda url, wait: True)
    monkeypatch.setattr(session_supervisor, "controller_for", lambda args, cli: object())
    monkeypatch.setattr(session_supervisor, "pinned", lambda args, cli: cli)
    monkeypatch.setattr(session_supervisor, "cmd_reanchor", lambda ctrl, wait: 0)
    monkeypatch.setattr(session_supervisor, "cmd_rollout",
                        lambda cli, ctrl, wait, force: calls.append("rollout") or rollout_rc["value"])

    cli = ClaudeCLI(tmp_path / "claude")
    flag = tmp_path / "retry.flag"
    base_args = dict(check=False, session=None, reanchor=False, wait=0.0,
                     workspace_url="http://127.0.0.1:8850", state_dir=tmp_path,
                     retry_state_file=flag)

    # retry-only with no flag skips cleanly
    assert respawn_mod.run_respawn(SimpleNamespace(**base_args, retry_only=True), cli) == 0
    assert calls == [] and json.loads(capsys.readouterr().out)["status"] == "skipped"

    # initial respawn fails -> writes retry flag
    assert respawn_mod.run_respawn(SimpleNamespace(**base_args, retry_only=False), cli) == 1
    assert flag.exists() and len(calls) == 1

    # retry-only clears flag and re-runs respawn
    rollout_rc["value"] = 0
    assert respawn_mod.run_respawn(SimpleNamespace(**base_args, retry_only=True), cli) == 0
    assert not flag.exists() and len(calls) == 2

    # subsequent retry-only skips cleanly
    assert respawn_mod.run_respawn(SimpleNamespace(**base_args, retry_only=True), cli) == 0
    assert len(calls) == 2


class _FakeLaunchctl:
    """In-memory launchctl for the gui domain; other commands succeed with empty output."""

    def __init__(self) -> None:
        self.jobs: dict[str, list[str]] = {}
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        import plistlib

        from mpcore.process import ProcessResult

        cmd = list(argv)
        self.calls.append(cmd)

        def result(stdout=b"", rc=0, stderr=b""):
            return ProcessResult(argv=cmd, returncode=rc, stdout=stdout, stderr=stderr, timed_out=False,
                                 duration_ms=0.0)

        if len(cmd) > 2 and cmd[0].endswith("launchctl"):
            if cmd[1] == "print":
                if cmd[2] not in self.jobs:
                    return result(rc=113, stderr=b"Could not find service")
                args = "".join(f"\t\t{a}\n" for a in self.jobs[cmd[2]])
                return result(stdout=f"state = waiting\n\targuments = {{\n{args}\t}}\n".encode())
            if cmd[1] == "bootstrap":
                data = plistlib.loads(Path(cmd[3]).read_bytes())
                self.jobs[f"{cmd[2]}/{data['Label']}"] = data["ProgramArguments"]
                return result()
            if cmd[1] == "bootout":
                self.jobs.pop(cmd[2], None)
                return result()
        return result()


def _platform_profile(tmp_path):
    from mpcore.launchd import ServiceSpec

    return SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        enabled_modules=[],
        service_modules={},
        services=[
            ServiceSpec.model_validate({
                "label": "org.macos-platform.cpa-overrides",
                "program_arguments": ["/opt/homebrew/bin/tcc-anchor", "--once", "--",
                                      "/opt/homebrew/bin/mpclaude-cpa-overrides", "--agent"],
                "watch_paths": [str(tmp_path / "auth")], "start_interval": 1800, "run_at_load": True,
            }),
            ServiceSpec.model_validate({
                "label": "org.macos-platform.yolonot-keep-approvals",
                "program_arguments": ["/opt/homebrew/bin/tcc-anchor", "--once", "--",
                                      "/opt/homebrew/bin/mpclaude-yolonot-approvals"],
                "watch_paths": [str(tmp_path / "data" / "gw" / ".yolonot" / "sessions")], "run_at_load": True,
            }),
        ],
    )


def test_declared_agents_install_and_uninstall_one_label_at_a_time(tmp_path):
    from mpclaude import services

    profile = _platform_profile(tmp_path)
    fake = _FakeLaunchctl()
    agents = tmp_path / "agents"
    assert services.install_service(profile, "cpa-overrides", check=True, runner=fake, plist_dir=agents)[0] == "changed"
    assert not agents.exists() or not list(agents.glob("*.plist"))
    status, _ = services.install_service(profile, "cpa-overrides", runner=fake, plist_dir=agents)
    assert status == "changed" and (agents / "org.macos-platform.cpa-overrides.plist").is_file()
    assert any(label.endswith("org.macos-platform.cpa-overrides") for label in fake.jobs)
    assert not (agents / "org.macos-platform.yolonot-keep-approvals.plist").exists()
    assert services.install_service(profile, "cpa-overrides", runner=fake, plist_dir=agents)[0] == "ok"
    assert services.install_service(profile, "yolonot-keep-approvals", runner=fake, plist_dir=agents)[0] == "changed"
    status, _ = services.uninstall_service(profile, "cpa-overrides", runner=fake, plist_dir=agents)
    assert status == "changed" and not (agents / "org.macos-platform.cpa-overrides.plist").exists()
    assert (agents / "org.macos-platform.yolonot-keep-approvals.plist").is_file()
    assert services.install_service(profile, "colab-keepalive", runner=fake, plist_dir=agents)[0] == "missing"


def test_yolonot_expands_templates_avoids_literal_dirs_and_retires_legacy(tmp_path: Path, monkeypatch, capsys) -> None:
    import plistlib
    from mpclaude import claude_setup, services

    home = tmp_path / "home"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)

    legacy_label = "com.local.yolonot-keep-approvals"
    legacy_plist = agents / f"{legacy_label}.plist"
    legacy_plist.write_bytes(plistlib.dumps({
        "Label": legacy_label,
        "ProgramArguments": ["/usr/bin/true"],
        "RunAtLoad": True,
    }))

    events: list[tuple[str, str]] = []

    class _TrackingLaunchctl(_FakeLaunchctl):
        def __call__(self, argv):
            cmd = list(argv)
            if len(cmd) > 2 and cmd[0].endswith("launchctl") and cmd[1] in ("bootout", "bootstrap"):
                events.append((cmd[1], cmd[2] if cmd[1] == "bootout" else Path(cmd[3]).stem))
            return super().__call__(argv)

    fake = _TrackingLaunchctl()
    fake.jobs[f"gui/{os.getuid()}/{legacy_label}"] = ["/usr/bin/true"]

    profile_yaml = tmp_path / "profile.yaml"
    profile_yaml.write_text(
        "state_dir: '{home}/Library/Application Support/mactrl'\n"
        "enabled_modules: [integrations]\n"
        "service_modules:\n"
        "  org.macos-platform.yolonot-keep-approvals: integrations\n"
        "service_retired_labels:\n"
        "  org.macos-platform.yolonot-keep-approvals:\n"
        "    - com.local.yolonot-keep-approvals\n"
        "services:\n"
        "  - label: org.macos-platform.yolonot-keep-approvals\n"
        "    program_arguments:\n"
        "      - '{local_bin}/mpclaude-yolonot-approvals'\n"
        "    watch_paths:\n"
        "      - '{state_dir}/yolonot/sessions'\n"
        "    plist_dir: '{home}/Library/LaunchAgents'\n"
        "    run_at_load: true\n",
        encoding="utf-8",
    )

    # MACTRL_PROFILE takes precedence over MACCTL_PROFILE
    other_yaml = tmp_path / "other.yaml"
    other_yaml.write_text("services: []\n", encoding="utf-8")
    monkeypatch.setenv("MACTRL_PROFILE", str(profile_yaml))
    monkeypatch.setenv("MACCTL_PROFILE", str(other_yaml))

    real_install = services.install_service
    monkeypatch.setattr(services, "install_service", lambda *a, **k: real_install(*a, **{**k, "runner": fake}))

    assert claude_setup.main(["yolonot", "install", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "changed"
    assert not (cwd / "{state_dir}").exists()
    assert not (cwd / "{home}").exists()
    assert (home / "Library" / "Application Support" / "mactrl" / "yolonot" / "sessions").is_dir()
    assert not legacy_plist.exists()
    assert (agents / "org.macos-platform.yolonot-keep-approvals.plist").is_file()
    bootout_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootout" and tgt.endswith(legacy_label))
    boot_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootstrap" and tgt == "org.macos-platform.yolonot-keep-approvals")
    assert bootout_idx < boot_idx


def test_configured_vault_expands_home_and_config_dir_templates(tmp_path: Path, monkeypatch) -> None:
    from mpclaude import knowledge_location

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    bundle = tmp_path / "bundle" / "settings.yaml"
    bundle.parent.mkdir()
    bundle.write_text('knowledge:\n  vault_dir: "{home}/Documents/KnowledgeVault"\n', encoding="utf-8")
    assert knowledge_location.configured_vault(bundle) == home / "Documents" / "KnowledgeVault"

    bundle_cfg = tmp_path / "bundle" / "settings-rel.yaml"
    bundle_cfg.write_text('knowledge:\n  vault_dir: "{config_dir}/Vault"\n', encoding="utf-8")
    assert knowledge_location.configured_vault(bundle_cfg) == bundle_cfg.resolve().parent / "Vault"


def test_claude_explain_hook_phase_in_manifest_and_runner(machine) -> None:
    from mpclaude import manifest

    wm = manifest.wrapper_manifest()
    phases_by_name = {p["name"]: p for p in wm["phases"]}
    phase = phases_by_name["claude-explain-hook"]
    assert phase["argv"] == ["mpclaude-setup", "apply", "--only", "concept-explain"]
    assert phase["after"] == "claude-kill-guard"
    assert phase["before"] == "host"
    assert phase["dry_run_args"] == ["--dry-run"]
    assert phase["json_args"] == ["--json"]

    assert phases.run_explain_hook_phase(machine.profile, dry_run=True)["status"] == "changed"
    assert phases.run_explain_hook_phase(machine.profile, dry_run=False)["status"] == "changed"
    assert (machine.home / "Library" / "Application Support" / "mactrl" / "explain-hook.key").is_file()
    assert phases.run_explain_hook_phase(machine.profile, dry_run=False)["status"] == "ok"


def test_claude_md_dry_run_json_and_error_reporting(tmp_path: Path, monkeypatch, capsys) -> None:
    from mpclaude import claude_setup

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    cfg_dir = tmp_path / "private"
    cfg_dir.mkdir()
    global_md = cfg_dir / "global-CLAUDE.md"
    global_md.write_text("# rules\n", encoding="utf-8")
    tools_src = cfg_dir / "claude-select-tools.txt"
    tools_src.write_text("tool1 | Tool One | ~ | /usr/bin/true\n", encoding="utf-8")
    integration = cfg_dir / "integration.yaml"
    integration.write_text(
        "global_claude_md: global-CLAUDE.md\n"
        "claude_select_tools_source: claude-select-tools.txt\n"
        "legacy_block_names: [OldRepo]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("MPCLAUDE_SETTINGS", str(integration))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    profile = SimpleNamespace(services=[], machine=None)

    # 1. Dry-run with planned changes (both CLAUDE.md and tools file) -> rc=0, status="changed", actions populated
    rc = claude_setup.main(["claude-md", "--source", str(global_md), "--dry-run", "--json"])
    assert rc == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["status"] == "changed"
    assert len(dry_payload["actions"]) == 2
    assert any("lacks the current import block" in a for a in dry_payload["actions"])
    assert any("does not match" in a for a in dry_payload["actions"])
    assert not (home / ".claude" / "CLAUDE.md").exists()
    assert not (home / ".config" / "mpclaude" / "claude-select-tools.txt").exists()

    # Phase API dry-run also returns status="changed" with actions
    phase_dry = phases.run_claude_md_phase(profile, dry_run=True)
    assert phase_dry["status"] == "changed"
    assert len(phase_dry["actions"]) == 2

    # Direct --check CLI contract still returns rc=1 on would-change
    assert claude_setup.main(["claude-md", "--source", str(global_md), "--check"]) == 1
    capsys.readouterr()

    # 2. Apply, then dry-run with nothing to change -> rc=0, status="ok"
    assert claude_setup.main(["claude-md", "--source", str(global_md), "--json"]) == 0
    applied_payload = json.loads(capsys.readouterr().out)
    assert applied_payload["status"] == "changed" and len(applied_payload["actions"]) == 2

    assert claude_setup.main(["claude-md", "--source", str(global_md), "--dry-run", "--json"]) == 0
    clean_payload = json.loads(capsys.readouterr().out)
    assert clean_payload["status"] == "ok" and clean_payload["actions"] == []

    # Only tools file drifts -> dry-run reports planned change, not failure
    tools_dest = home / ".config" / "mpclaude" / "claude-select-tools.txt"
    tools_dest.write_text("stale\n", encoding="utf-8")
    assert claude_setup.main(["claude-md", "--source", str(global_md), "--dry-run", "--json"]) == 0
    tools_drift = json.loads(capsys.readouterr().out)
    assert tools_drift["status"] == "changed"
    assert tools_drift["actions"] == [f"{tools_dest} does not match {tools_src}."]
    assert claude_setup.main(["claude-md", "--source", str(global_md), "--check"]) == 1
    capsys.readouterr()

    # Phase API dry-run when clean -> status="ok"
    assert claude_setup.main(["claude-md", "--source", str(global_md)]) == 0
    capsys.readouterr()
    phase_ok = phases.run_claude_md_phase(profile, dry_run=True)
    assert phase_ok["status"] == "ok" and phase_ok["actions"] == []

    # 3. Genuine errors -> rc=1 and status="failed" in both CLI (--json) and phase API
    assert claude_setup.main(["claude-md", "--source", str(tmp_path / "missing.md"), "--dry-run", "--json"]) == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["status"] == "failed" and "not found" in err_payload["message"]

    assert claude_setup.main(["claude-md", "--source", "relative.md", "--dry-run", "--json"]) == 1
    rel_payload = json.loads(capsys.readouterr().out)
    assert rel_payload["status"] == "failed" and "absolute path" in rel_payload["message"]

    # Missing configured source file in phase API -> status="failed"
    missing_cfg = cfg_dir / "missing.yaml"
    missing_cfg.write_text("global_claude_md: does-not-exist.md\n", encoding="utf-8")
    monkeypatch.setenv("MPCLAUDE_SETTINGS", str(missing_cfg))
    phase_err = phases.run_claude_md_phase(profile, dry_run=True)
    assert phase_err["status"] == "failed" and "not found" in phase_err["message"]

    # Missing source entirely -> rc=1 and status="failed"
    monkeypatch.delenv("MPCLAUDE_SETTINGS", raising=False)
    assert claude_setup.main(["claude-md", "--dry-run", "--json"]) == 1
    nosrc_payload = json.loads(capsys.readouterr().out)
    assert nosrc_payload["status"] == "failed" and "global_claude_md" in nosrc_payload["message"]


def test_claude_install_service_defers_replacement_when_retired_legacy_is_deferred(
    tmp_path: Path, monkeypatch,
) -> None:
    """D-36: mpclaude.services.install_service skips bootstrapping replacement if retired legacy is deferred."""
    from mpclaude import services
    from mpcore import launchd as core_launchd
    from mpcore.launchd import ServiceSpec, render_plist_bytes
    from mpcore.process import ProcessResult

    agents = tmp_path / "agents"
    agents.mkdir()
    anchor = "/Applications/Workspace Host.app/Contents/MacOS/workspace-host"
    legacy_spec = ServiceSpec(
        label="com.local.yolonot-keep-approvals",
        program_arguments=[anchor, "--", "/usr/bin/true"],
        plist_dir=str(agents),
    )
    (agents / "com.local.yolonot-keep-approvals.plist").write_bytes(render_plist_bytes(legacy_spec))
    new_spec = ServiceSpec(
        label="org.macos-platform.yolonot-keep-approvals",
        program_arguments=[anchor, "--", "/usr/bin/true"],
        plist_dir=str(agents),
    )
    profile = SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        enabled_modules=["gateway-cutover"],
        service_modules={"org.macos-platform.yolonot-keep-approvals": "gateway-cutover"},
        service_retired_labels={"org.macos-platform.yolonot-keep-approvals": ["com.local.yolonot-keep-approvals"]},
        services=[new_spec],
        host=SimpleNamespace(anchor=SimpleNamespace(executable=anchor)),
    )
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 700 if pid == 999 else 1)

    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[0] == "/bin/ps":
            return ProcessResult(argv=list(argv), returncode=0, stdout=b" 700 1 workspace-host\n 999 1 escaped\n",
                                 stderr=b"", timed_out=False, duration_ms=0.0)
        if argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/com.local.yolonot-keep-approvals"):
            return ProcessResult(argv=list(argv), returncode=0, stdout=b"state = running\npid = 700\n",
                                 stderr=b"", timed_out=False, duration_ms=0.0)
        return ProcessResult(argv=list(argv), returncode=113, stdout=b"", stderr=b"Could not find service",
                             timed_out=False, duration_ms=0.0)

    status, msg = services.install_service(profile, "yolonot-keep-approvals", runner=runner, plist_dir=agents)
    assert status == "failed" and "com.local.yolonot-keep-approvals" in msg
    assert not any(c[:2] == ["/bin/launchctl", "bootstrap"] for c in calls)
    assert not (agents / "org.macos-platform.yolonot-keep-approvals.plist").exists()


def test_claude_env_phase_and_command_reconcile_declared_settings_env(machine, monkeypatch) -> None:
    from mpclaude import manifest

    wm = manifest.wrapper_manifest()
    phases_by_name = {p["name"]: p for p in wm["phases"]}
    phase = phases_by_name["claude-env"]
    assert phase["argv"] == ["mpclaude-setup", "apply", "--only", "integration-env"]
    assert phase["after"] == "claude-subagents"
    assert phase["before"] == "host"
    assert "claude-env" in wm["commands"]

    # Without settings_env configured, the phase skips cleanly.
    assert phases.run_env_phase(machine.profile, dry_run=True)["status"] == "skipped"

    cfg = machine.home / "private-integration.yaml"
    cfg.write_text(
        "settings_env:\n"
        "  CLAUDE_CODE_SILENT_TURN_REMINDER: '1'\n"
        "  CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS: '45'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MPCLAUDE_SETTINGS", str(cfg))

    assert phases.run_env_phase(machine.profile, dry_run=True)["status"] == "changed"
    assert phases.run_env_phase(machine.profile, dry_run=False)["status"] == "changed"
    assert phases.run_env_phase(machine.profile, dry_run=False)["status"] == "ok"
    data = json.loads((machine.home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert data["env"]["CLAUDE_CODE_SILENT_TURN_REMINDER"] == "1"
    assert data["env"]["CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS"] == "45"
    assert commands.macctl_command(machine.profile, "claude-env", ["--check"]) == 0
