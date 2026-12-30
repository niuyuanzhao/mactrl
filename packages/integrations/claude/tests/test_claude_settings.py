"""settings.json ownership engine, managed declarations and the mpclaude-setup installer."""

from __future__ import annotations

import json
import os
import plistlib
from pathlib import Path

import pytest

from mpclaude import claude_profile, claude_setup, settings as st
from mpcore.fs import DigestMismatchError

LEGACY_KILL = {"matcher": "Bash", "hooks": [{"type": "command", "timeout": 10.0,
                                             "command": "/usr/bin/python3 -B /legacy/claude/kill_guard_hook.py"}]}
FOREIGN = {"matcher": "Bash", "hooks": [{"type": "command", "command": "user-tool --check"}]}


def _write(path: Path, data: dict) -> bytes:
    raw = st.render_settings(data)
    path.write_bytes(raw)
    return raw


def _ctx(tmp_path: Path) -> claude_profile.SetupContext:
    return claude_profile.SetupContext(bin_dir=tmp_path / "bin")


def test_merge_hooks_claims_retired_markers_and_keeps_foreign_inner_hooks(tmp_path):
    decl = claude_profile.kill_guard_declaration(_ctx(tmp_path))
    mixed = {"matcher": "Bash", "hooks": [*FOREIGN["hooks"], *LEGACY_KILL["hooks"]]}
    data = {"hooks": {"PreToolUse": [mixed]}}
    changed, found, stale = st.merge_hooks(data, decl.hooks, decl.markers)
    assert (changed, found, stale) == (True, True, ["PreToolUse"])
    assert data["hooks"]["PreToolUse"] == [dict(decl.hooks["PreToolUse"]), FOREIGN]
    again = json.loads(json.dumps(data))
    assert st.merge_hooks(again, decl.hooks, decl.markers) == (False, True, [])
    assert st.merge_hooks(again, decl.hooks, decl.markers, uninstall=True) == (True, True, [])
    assert again == {"hooks": {"PreToolUse": [FOREIGN]}}
    with pytest.raises(ValueError):
        st.merge_hooks({}, decl.hooks, ())


def test_value_rules_accept_equivalents_refuse_conflicts_and_replace_on_request():
    truthy = st.ValueRule(("env", "DISABLE_AUTOUPDATER"), "1", st.truthy_string)
    data = {"env": {"DISABLE_AUTOUPDATER": "true"}}
    assert st.assert_value(data, truthy) is False
    data = {"env": {"DISABLE_AUTOUPDATER": "0"}}
    with pytest.raises(st.OutsideKeysError) as err:
        st.assert_value(data, truthy)
    assert err.value.outside_keys == ("env.DISABLE_AUTOUPDATER",)
    assert st.assert_value(data, truthy, replace=True) is True and data["env"]["DISABLE_AUTOUPDATER"] == "1"
    nested = st.ValueRule(("worktree", "bgIsolation"), "none")
    fresh: dict = {}
    assert st.assert_value(fresh, nested) and fresh == {"worktree": {"bgIsolation": "none"}}
    assert st.assert_value(fresh, nested, uninstall=True) and fresh == {"worktree": {}}
    timeout = st.ValueRule(("env", "API_TIMEOUT_MS"), "1200000", st.integer_at_least(1200000))
    assert st.assert_value({"env": {"API_TIMEOUT_MS": "1800000"}}, timeout) is False
    with pytest.raises(st.OutsideKeysError):
        st.assert_value({"env": {"API_TIMEOUT_MS": 600000}}, timeout)
    with pytest.raises(ValueError):
        st.assert_value({"env": {"API_TIMEOUT_MS": True}}, timeout)
    with pytest.raises(ValueError):
        st.assert_value({"env": "not-an-object"}, truthy)


def test_permissions_are_owned_by_membership():
    rules = st.PermissionRules(allow=("A",), deny=("D1", "D2"))
    data = {"permissions": {"allow": ["user"], "deny": ["D2"], "defaultMode": "plan"}}
    assert st.merge_permissions(data, rules) is True
    assert data["permissions"] == {"allow": ["user", "A"], "deny": ["D2", "D1"], "defaultMode": "plan"}
    assert st.merge_permissions(data, rules) is False
    assert st.inspect_permissions(data, rules) == {"allow": True, "deny": True}
    assert st.merge_permissions(data, rules, uninstall=True) is True
    assert data["permissions"] == {"allow": ["user"], "defaultMode": "plan"}
    with pytest.raises(ValueError):
        st.merge_permissions({"permissions": {"deny": "D1"}}, rules)


def test_reconciler_writes_once_with_backups_and_stays_byte_identical(tmp_path):
    path = tmp_path / "settings.json"
    original = _write(path, {"model": "opus", "hooks": {"PreToolUse": [LEGACY_KILL, FOREIGN]}})
    os.chmod(path, 0o640)
    decls = claude_profile.declarations(_ctx(tmp_path), only=("kill-guard", "autoupdater"))
    reconciler = st.SettingsReconciler(path, decls, rotate_dir=tmp_path / "rot")
    assert reconciler.apply(check=True).changed and path.read_bytes() == original
    report = reconciler.apply()
    assert report.written and report.owners_changed == ("kill-guard", "autoupdater")
    assert report.stale_events == {"kill-guard": ("PreToolUse",)}
    assert (tmp_path / "settings.json.bak").read_bytes() == original
    assert [p.read_bytes() for p in (tmp_path / "rot").glob("*.json")] == [original]
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    data = json.loads(path.read_bytes())
    assert data["env"] == {"DISABLE_AUTOUPDATER": "1"} and data["model"] == "opus"
    assert data["hooks"]["PreToolUse"][1] == FOREIGN and len(data["hooks"]["PreToolUse"]) == 2
    assert data["permissions"]["deny"] == list(claude_profile.kill_guard.DENY_RULES)
    after = path.read_bytes()
    second = reconciler.apply()
    assert not second.changed and not second.written and path.read_bytes() == after
    assert all(row["on"] for row in reconciler.inspect())
    removed = reconciler.remove()
    assert removed.written
    assert json.loads(path.read_bytes()) == {"model": "opus", "hooks": {"PreToolUse": [FOREIGN]}, "env": {}}


def test_rotation_keeps_the_newest_copies(tmp_path):
    path = tmp_path / "settings.json"
    _write(path, {"n": 0})
    for n in range(1, 6):
        raw = path.read_bytes()
        st.save_settings(path, {"n": n}, expected=raw, rotate_dir=tmp_path / "rot", keep=3)
    kept = sorted((tmp_path / "rot").glob("*.json"))
    assert [json.loads(p.read_bytes())["n"] for p in kept] == [2, 3, 4]


def test_conflicts_and_concurrent_writes_never_lose_data(tmp_path):
    path = tmp_path / "settings.json"
    original = _write(path, {"env": {"CLAUDE_CODE_SUBAGENT_MODEL": "custom"}})
    decls = claude_profile.declarations(_ctx(tmp_path), only=("subagent-routing", "gateway-hints"))
    report = st.SettingsReconciler(path, decls).apply()
    assert report.errors.keys() == {"subagent-routing"} and report.owners_changed == ("gateway-hints",)
    data = json.loads(path.read_bytes())
    assert data["env"] == {"CLAUDE_CODE_SUBAGENT_MODEL": "custom", "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "1"}
    replaced = st.SettingsReconciler(path, decls, replace=True).apply()
    assert replaced.owners_changed == ("subagent-routing",)
    with pytest.raises(DigestMismatchError):
        st.save_settings(path, {"lost": True}, expected=original)
    assert "lost" not in json.loads(path.read_bytes())


def test_reader_rejects_symlinks_and_non_objects_without_writing(tmp_path):
    target = tmp_path / "real.json"
    target.write_text("{}")
    link = tmp_path / "settings.json"
    link.symlink_to(target)
    decls = claude_profile.declarations(_ctx(tmp_path), only=("bg-isolation",))
    with pytest.raises(ValueError):
        st.SettingsReconciler(link, decls).apply()
    plain = tmp_path / "plain.json"
    plain.write_text("[1]")
    with pytest.raises(ValueError):
        st.SettingsReconciler(plain, decls).apply()
    assert plain.read_text() == "[1]" and target.read_text() == "{}"
    absent = tmp_path / "absent" / "settings.json"
    assert st.SettingsReconciler(absent, decls).inspect()[0]["on"] is False
    assert not absent.parent.exists()


def test_notify_profile_uses_native_manual_postcompact_and_hardened_curl(tmp_path):
    ctx = _ctx(tmp_path)
    endpoint = ctx.workspace_url + "/api/push/notify"
    notify = claude_profile.notify_declaration(ctx)
    command = {
        "type": "command", "timeout": 12.0,
        "command": (
            "umask 077; curl -q -fsS --noproxy '*' -m 8 -X POST -H 'Content-Type: application/json' "
            f"--data-binary @- {endpoint} >/dev/null 2>>\"${{TMPDIR:-/tmp}}/workspace-notify-hook.err\" || true"
        ),
    }
    assert notify.hooks == {
        "Notification": {"matcher": "permission_prompt", "hooks": [command]},
        "PostCompact": {"matcher": "manual", "hooks": [command]},
    }
    assert endpoint in notify.markers
    for metadata in (notify.labels, notify.why, notify.risk_off):
        assert metadata.keys() == notify.hooks.keys()


def test_merge_hooks_sweeps_retired_notify_events_preserving_foreign_hooks(tmp_path):
    ctx = _ctx(tmp_path)
    notify = claude_profile.notify_declaration(ctx)
    legacy_cmd = "curl -sS -m 8 -X POST --data-binary @- http://127.0.0.1:8850/api/push/notify >/dev/null 2>&1 || true"
    legacy_entry = lambda matcher: {"matcher": matcher, "hooks": [{"type": "command", "command": legacy_cmd, "timeout": 12}]}
    foreign_pre = {"matcher": ".*", "hooks": [{"type": "command", "command": "custom-precompact"}]}
    path = tmp_path / "settings.json"
    _write(path, {
        "hooks": {
            "Notification": [legacy_entry("permission_prompt")],
            "PreCompact": [legacy_entry(".*"), foreign_pre],
            "SessionStart": [legacy_entry("compact")],
        }
    })
    reconciler = st.SettingsReconciler(path, (notify,))
    report = reconciler.apply()
    assert report.written and report.owners_changed == ("notify",)
    assert set(report.stale_events["notify"]) == {"Notification", "PreCompact", "SessionStart"}
    data = json.loads(path.read_bytes())
    assert set(data["hooks"]) == {"Notification", "PostCompact", "PreCompact"}
    assert data["hooks"]["PreCompact"] == [foreign_pre]
    assert "SessionStart" not in data["hooks"]
    assert data["hooks"]["PostCompact"] == [dict(notify.hooks["PostCompact"])]
    again = reconciler.apply()
    assert not again.changed and not again.written
    # Uninstall also sweeps any stray retired event holding our markers.
    data["hooks"]["SessionStart"] = [legacy_entry("compact")]
    _write(path, data)
    removed = reconciler.remove()
    assert removed.written
    after_remove = json.loads(path.read_bytes())
    assert after_remove == {"hooks": {"PreCompact": [foreign_pre]}}


def test_profile_hook_commands_match_the_legacy_wire_shape(tmp_path):
    ctx = _ctx(tmp_path)
    voice = claude_profile.voice_declaration(ctx).hooks
    assert voice["PermissionRequest"]["hooks"][0]["command"] == (
        "curl -fsS -m 118 -X POST --data-binary @- http://127.0.0.1:8850/api/voice/hook 2>/dev/null || true")
    assert voice["PostToolUse"]["hooks"][0]["command"].endswith(">/dev/null 2>&1 || true")
    icloud = claude_profile.icloud_declaration(ctx).hooks["PreToolUse"]
    assert icloud["matcher"] == r"^(Read|Grep|Edit|NotebookEdit)$" and icloud["hooks"][0]["timeout"] == 50.0
    bridge = claude_profile.auto_mode_bridge_declaration(ctx)
    command = bridge.hooks["PreToolUse"]["hooks"][0]["command"]
    assert command.count("curl ") == 1 and "http://127.0.0.1:9223/api/auto-mode-bridge" in command
    assert f"{tmp_path}/bin/mpclaude-review-files http://127.0.0.1:9223/api/auto-mode-bridge" in command
    explain = claude_profile.concept_explain_declaration(ctx).hooks["PreToolUse"]
    assert explain["hooks"][0]["command"] == (
        f"{tmp_path}/bin/mpclaude-explain-hook --hook http://127.0.0.1:8850/api/explain/handoff/attest")
    with pytest.raises(ValueError):
        claude_profile.SetupContext(bin_dir=Path("relative"))
    with pytest.raises(ValueError):
        claude_profile.declarations(ctx, only=("nonexistent",))


def _setup(tmp_path: Path, *extra: str) -> int:
    return claude_setup.main([
        extra[0], "--settings", str(tmp_path / "claude" / "settings.json"), "--bin-dir", str(tmp_path / "bin"),
        "--home", str(tmp_path / "home"), "--explain-key", str(tmp_path / "ws" / "explain-hook.key"),
        "--lsregister", "/usr/bin/true", *extra[1:],
    ])


def test_installer_cli_applies_everything_idempotently_and_cleans_opt_out_artifacts(tmp_path, capsys):
    home = tmp_path / "home"
    versions = home / ".local/share/claude/versions"
    versions.mkdir(parents=True)
    (versions / "2.1.300").write_text("binary")
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/claude").symlink_to(versions / "2.1.300")
    app = home / claude_setup.URL_HANDLER_APP / "Contents"
    app.mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": claude_setup.URL_HANDLER_BUNDLE_ID}))
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    _write(claude_dir / "settings.json", {"hooks": {"PreToolUse": [LEGACY_KILL]}})

    assert _setup(tmp_path, "apply", "--check") == 1
    assert (home / ".local/bin/claude").is_symlink()
    assert _setup(tmp_path, "apply") == 0
    data = json.loads((claude_dir / "settings.json").read_bytes())
    assert set(data["hooks"]) == {"PreToolUse", "PostToolUse", "Notification", "PostCompact", "Stop",
                                  "SubagentStop", "StopFailure", "PermissionRequest"}
    pre = [entry["hooks"][0]["command"] for entry in data["hooks"]["PreToolUse"]]
    assert len(pre) == 4 and not any("kill_guard_hook.py" in command for command in pre)
    assert data["env"]["CLAUDE_CODE_AUTO_MODE_SERVER"] == "1" and data["worktree"] == {"bgIsolation": "none"}
    assert data["enableArtifact"] is False and data["disableDeepLinkRegistration"] == "disable"
    assert not (home / ".local/bin/claude").exists() and not (versions / "2.1.300").exists()
    assert not (home / claude_setup.URL_HANDLER_APP).exists()
    assert (tmp_path / "ws" / "explain-hook.key").exists()
    snapshot = (claude_dir / "settings.json").read_bytes()
    assert _setup(tmp_path, "apply", "--check") == 0 and _setup(tmp_path, "apply") == 0
    assert (claude_dir / "settings.json").read_bytes() == snapshot
    assert _setup(tmp_path, "status") == 0
    assert _setup(tmp_path, "remove") == 0
    assert "hooks" not in json.loads((claude_dir / "settings.json").read_bytes())
    capsys.readouterr()


def test_native_shadow_keeps_executing_binaries(tmp_path):
    versions = tmp_path / ".local/share/claude/versions"
    versions.mkdir(parents=True)
    busy, idle = versions / "busy", versions / "idle"
    busy.write_text("b")
    idle.write_text("i")
    removed = claude_setup.remove_native_shadow(tmp_path, executing=lambda paths: {os.path.realpath(busy)})
    assert removed == [str(idle)] and busy.exists() and not idle.exists()
    other = tmp_path / "Applications" / "Claude Code URL Handler.app" / "Contents"
    other.mkdir(parents=True)
    (other / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.other"}))
    assert claude_setup.remove_url_handler(tmp_path, lsregister="/usr/bin/false") is None


def test_claude_md_import_block_replaces_retired_block_and_preserves_user_text(tmp_path):
    source = tmp_path / "global-CLAUDE.md"
    source.write_text("# rules\n")
    dest = tmp_path / "CLAUDE.md"
    dest.write_text("# >>> OldRepo >>>\n@/old/path/global-CLAUDE.md\n# <<< OldRepo <<<\n\nmy own notes\n")
    args = ["claude-md", "--source", str(source), "--dest", str(dest), "--legacy-block-name", "OldRepo"]
    assert claude_setup.main([*args, "--check"]) == 1
    assert claude_setup.main(args) == 0
    assert dest.read_text() == f"# >>> macos-platform >>>\n@{source}\n# <<< macos-platform <<<\n\nmy own notes\n"
    assert claude_setup.main([*args, "--check"]) == 0
    assert claude_setup.main([*args, "--uninstall"]) == 0
    assert dest.read_text() == "my own notes\n"
    assert claude_setup.main(["claude-md", "--source", "relative.md", "--dest", str(dest)]) == 1
    assert claude_setup.main(["claude-md", "--source", str(tmp_path / "missing.md"), "--dest", str(dest)]) == 1


def test_default_bin_dir_keeps_the_path_link_farm_not_the_versioned_target(tmp_path, monkeypatch):
    cellar = tmp_path / "Cellar" / "pkg" / "1.0" / "bin"
    cellar.mkdir(parents=True)
    for name in ("mpclaude-kill-guard", "mpclaude-explain-hook"):
        real = cellar / name
        real.write_text("#!/bin/sh\n")
        real.chmod(0o755)
    farm = tmp_path / "bin"
    farm.mkdir()
    for name in ("mpclaude-kill-guard", "mpclaude-explain-hook"):
        (farm / name).symlink_to(cellar / name)
    monkeypatch.setenv("PATH", f"{farm}{os.pathsep}/usr/bin:/bin")
    settings = tmp_path / "settings.json"
    assert claude_setup.main([
        "apply", "--settings", str(settings), "--only", "concept-explain",
        "--explain-key", str(tmp_path / "explain-hook.key"),
    ]) == 0
    command = json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command.startswith(f"{farm}/mpclaude-explain-hook ") and "Cellar" not in command


def test_kill_guard_declaration_uses_system_python_not_uv_console_script(tmp_path, monkeypatch):
    """S-54: kill-guard PreToolUse hook invokes /usr/bin/python3 -I -B <state_dir>/claude/hooks/kill_guard.py."""
    import shlex
    import subprocess

    state_root = tmp_path / "mactrl-state"
    monkeypatch.setenv("MACTRL_STATE_DIR", str(state_root))
    monkeypatch.delenv("MPCLAUDE_STATE_DIR", raising=False)

    staged_script, changed = claude_profile.stage_kill_guard_hook()
    assert changed is True
    assert staged_script == (state_root / "claude" / "hooks" / "kill_guard.py").resolve()
    assert (staged_script.parent / "shell_lexer.py").is_file()
    # Second stage call is a clean no-op.
    _, changed2 = claude_profile.stage_kill_guard_hook()
    assert changed2 is False

    ctx = _ctx(tmp_path)
    decl = claude_profile.kill_guard_declaration(ctx)
    cmd = decl.hooks["PreToolUse"]["hooks"][0]["command"]
    assert cmd.startswith("/usr/bin/python3 -I -B ")
    assert "mpclaude-kill-guard" not in cmd
    assert str(staged_script) in cmd
    assert "/uv/python/" not in cmd

    # Claims both old uv console-script hook and legacy kill_guard_hook.py without duplication.
    old_uv_hook = {"matcher": "Bash", "hooks": [{"type": "command", "timeout": 10.0,
                                                 "command": str(tmp_path / ".local" / "bin" / "mpclaude-kill-guard")}]}
    data = {"hooks": {"PreToolUse": [old_uv_hook, LEGACY_KILL, FOREIGN]}}
    changed_h, found, stale = st.merge_hooks(data, decl.hooks, decl.markers)
    assert (changed_h, found, stale) == (True, True, ["PreToolUse"])
    assert data["hooks"]["PreToolUse"] == [dict(decl.hooks["PreToolUse"]), FOREIGN]

    # Executes cleanly under /usr/bin/python3 -I -B with empty PYTHONPATH and no venv, completely
    # independent of the package source directory.
    argv = shlex.split(cmd)
    denied = subprocess.run(
        argv,
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "pkill -f node_server"}}),
        text=True, capture_output=True, timeout=15,
        env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert denied.returncode == 0, denied.stderr
    assert json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    allowed = subprocess.run(
        argv,
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "kill 12345"}}),
        text=True, capture_output=True, timeout=15,
        env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert allowed.returncode == 0 and allowed.stdout == ""


def test_save_settings_preserves_0600_creates_0600_and_tightens_world_readable(tmp_path):
    """D-25: save_settings creates 0600, preserves 0600, and tightens 0644 to 0600 (never loosens)."""
    new_path = tmp_path / "new-settings.json"
    st.save_settings(new_path, {"env": {"ANTHROPIC_AUTH_TOKEN": "tok"}}, expected=None)
    assert (new_path.stat().st_mode & 0o777) == 0o600

    # Preserves 0600 across updates.
    raw = new_path.read_bytes()
    st.save_settings(new_path, {"env": {"ANTHROPIC_AUTH_TOKEN": "tok", "X": "1"}}, expected=raw)
    assert (new_path.stat().st_mode & 0o777) == 0o600

    # Tightens world-readable 0644 strictly to 0600.
    loose_path = tmp_path / "loose-settings.json"
    raw_loose = _write(loose_path, {"env": {"ANTHROPIC_AUTH_TOKEN": "tok"}})
    os.chmod(loose_path, 0o644)
    st.save_settings(loose_path, {"env": {"ANTHROPIC_AUTH_TOKEN": "tok", "Y": "2"}}, expected=raw_loose)
    mode_after = loose_path.stat().st_mode & 0o777
    assert mode_after == 0o600


def test_integration_settings_state_dir_matches_mpclaude_paths_state_dir(tmp_path):
    """D-27: integration_settings {state_dir} resolves identically to mpclaude.paths.state_dir()."""
    from mpclaude import integration_settings, paths as mpclaude_paths

    fake_home = tmp_path / "home"
    cfg_file = tmp_path / "integration.yaml"
    cfg_file.write_text("yolonot_data_root: '{state_dir}/containers/gateway'\n", encoding="utf-8")

    for env in (
        {"HOME": str(fake_home)},
        {"HOME": str(fake_home), "MACTRL_STATE_DIR": str(tmp_path / "mactrl-state")},
        {"HOME": str(fake_home), "MACTRL_STATE_DIR": str(tmp_path / "mactrl-state"),
         "MPCLAUDE_STATE_DIR": str(tmp_path / "override-state")},
    ):
        loaded = integration_settings.load_settings_file(cfg_file, env=env)
        expected_state = mpclaude_paths.state_dir(env)
        assert loaded.yolonot_data_root == expected_state / "containers" / "gateway"


def test_memory_auto_review_setting_is_an_optional_strict_boolean(tmp_path):
    from mpclaude.integration_settings import load_settings_file

    config = tmp_path / "integration.yaml"
    for source, expected in (("{}\n", True), ("memory_auto_review: false\n", False), ("memory_auto_review: true\n", True)):
        config.write_text(source)
        assert load_settings_file(config).memory_auto_review is expected
    for not_a_boolean in ('"false"', "null", "0"):
        config.write_text(f"memory_auto_review: {not_a_boolean}\n")
        with pytest.raises(ValueError, match="memory_auto_review"):
            load_settings_file(config)


def test_zero_argument_entry_points_for_the_control_panel(tmp_path, monkeypatch):
    from mpclaude import mcp

    monkeypatch.setenv("PATH", str(tmp_path))
    decls = claude_profile.managed_declarations()
    owners = [d.owner for d in decls]
    assert owners == list(claude_profile.owner_names(_ctx(tmp_path)))
    assert "canvas" not in owners and "colab" not in owners
    for decl in decls:
        for event, want in decl.hooks.items():
            assert "matcher" in want and want["hooks"][0]["type"] == "command", (decl.owner, event)
    assert set(mcp.managed_descriptions()) == {*mcp.MANAGED_SERVERS, *mcp.OPTIONAL_SERVERS}


def test_generic_external_fragments_from_dicts_and_fragment_dirs(tmp_path, capsys):
    canvas_fragment = {
        "owner": "canvas",
        "title": "Canvas LMS managed API",
        "hooks": {
            "PreToolUse": {
                "matcher": "Bash|Monitor",
                "command": "canvas-guard-hook",
                "args": [],
                "timeout": 10.0,
            }
        },
        "markers": ["canvas-guard-hook", "canvas_guard_hook.py"],
        "permissions": {
            "allow": ["mcp__canvas__canvas_status", "mcp__canvas__canvas_get", "mcp__canvas__canvas_download_file"],
            "ask": ["mcp__canvas__canvas_write", "mcp__canvas__canvas_upload_file", "mcp__canvas__canvas_graphql"],
            "deny": ["Read(~/.config/canvas-api/**)", "Edit(~/.config/canvas-api/**)", "Grep(~/.config/canvas-api/**)"],
        },
        "labels": {"PreToolUse": "Deny shell reads of the private token store"},
        "why": {"PreToolUse": "Read tools are allowed, write tools ask, and token reads are denied."},
        "risk_off": {"PreToolUse": "Shell commands could read the Canvas token."},
        "confirm_off": True,
    }
    colab_fragment = {
        "owner": "colab",
        "title": "Google Colab managed MCP",
        "permissions": {"allow": ["mcp__colab__*"]},
    }

    ctx = claude_profile.SetupContext(bin_dir=tmp_path / "bin", external_fragments=(canvas_fragment, colab_fragment))
    decls = claude_profile.declarations(ctx, only=("canvas", "colab"))
    assert [d.owner for d in decls] == ["canvas", "colab"]
    canvas_decl, colab_decl = decls
    assert canvas_decl.hooks["PreToolUse"]["hooks"][0]["command"] == f"{tmp_path}/bin/canvas-guard-hook"
    assert "canvas_guard_hook.py" in canvas_decl.markers
    assert canvas_decl.permissions.ask == (
        "mcp__canvas__canvas_write",
        "mcp__canvas__canvas_upload_file",
        "mcp__canvas__canvas_graphql",
    )
    assert canvas_decl.confirm_off is True
    assert colab_decl.permissions.allow == ("mcp__colab__*",)

    # Legacy marker claiming works identically on fragment-derived declarations.
    data = {"hooks": {"PreToolUse": [{"matcher": "Bash|Monitor", "hooks": [{
        "type": "command", "timeout": 10.0, "command": "/usr/bin/python3 -B /legacy/canvas/canvas_guard_hook.py"}]}]}}
    changed, _, stale = st.merge_hooks(data, canvas_decl.hooks, canvas_decl.markers)
    assert changed and stale == ["PreToolUse"] and len(data["hooks"]["PreToolUse"]) == 1

    # Load JSON + TOML fragments from a directory via mpclaude-setup --fragment-dir.
    frag_dir = tmp_path / "fragments"
    frag_dir.mkdir()
    (frag_dir / "10-canvas.json").write_text(json.dumps(canvas_fragment), encoding="utf-8")
    (frag_dir / "20-colab.toml").write_text(
        'owner = "colab"\n'
        'title = "Google Colab managed MCP"\n'
        '[permissions]\n'
        'allow = ["mcp__colab__*"]\n',
        encoding="utf-8",
    )
    settings_path = tmp_path / "settings.json"
    assert claude_setup.main([
        "apply", "--settings", str(settings_path), "--bin-dir", str(tmp_path / "bin"),
        "--fragment-dir", str(frag_dir), "--only", "canvas", "--only", "colab",
    ]) == 0
    written = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "mcp__colab__*" in written["permissions"]["allow"]
    assert "mcp__canvas__canvas_write" in written["permissions"]["ask"]
    assert written["hooks"]["PreToolUse"][0]["matcher"] == "Bash|Monitor"
    assert claude_setup.main([
        "remove", "--settings", str(settings_path), "--bin-dir", str(tmp_path / "bin"),
        "--fragment-dir", str(frag_dir), "--only", "canvas", "--only", "colab",
    ]) == 0
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "hooks" not in after and "permissions" not in after
    capsys.readouterr()


def test_integration_settings_env_reconciles_and_rejects_secrets(tmp_path, capsys):
    from mpclaude.integration_settings import load_settings_file

    plain = _ctx(tmp_path)
    assert "integration-env" not in claude_profile.owner_names(plain)
    assert claude_profile.declarations(plain, only=("integration-env",))[0].values == ()

    cfg_file = tmp_path / "integration.yaml"
    cfg_file.write_text(
        "settings_env:\n"
        "  CLAUDE_CODE_SILENT_TURN_REMINDER: '1'\n"
        "  CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS: 45\n",
        encoding="utf-8",
    )
    loaded = load_settings_file(cfg_file)
    assert loaded.settings_env == {
        "CLAUDE_CODE_SILENT_TURN_REMINDER": "1",
        "CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS": "45",
    }

    configured = claude_profile.SetupContext(bin_dir=tmp_path / "bin", settings_env=loaded.settings_env)
    assert "integration-env" in claude_profile.owner_names(configured)

    settings_path = tmp_path / "settings.json"
    base_args = [
        "--settings", str(settings_path),
        "--bin-dir", str(tmp_path / "bin"),
        "--integration-settings", str(cfg_file),
        "--only", "integration-env",
    ]
    assert claude_setup.main(["apply", *base_args, "--check"]) == 1
    assert claude_setup.main(["apply", *base_args]) == 0
    written = json.loads(settings_path.read_text(encoding="utf-8"))
    assert written["env"] == {
        "CLAUDE_CODE_SILENT_TURN_REMINDER": "1",
        "CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS": "45",
    }
    assert claude_setup.main(["apply", *base_args, "--check"]) == 0

    # Manual override (e.g. WebUI edit) is protected unless --replace is passed.
    written["env"]["CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS"] = "60"
    settings_path.write_text(json.dumps(written), encoding="utf-8")
    assert claude_setup.main(["apply", *base_args]) == 1
    assert json.loads(settings_path.read_text(encoding="utf-8"))["env"]["CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS"] == "60"
    assert claude_setup.main(["apply", *base_args, "--replace"]) == 0
    assert json.loads(settings_path.read_text(encoding="utf-8"))["env"]["CLAUDE_CODE_SILENT_TURN_REMINDER_SECONDS"] == "45"

    assert claude_setup.main(["remove", *base_args]) == 0
    assert json.loads(settings_path.read_text(encoding="utf-8")).get("env", {}) == {}
    capsys.readouterr()

    for bad_yaml in (
        "settings_env:\n  ANTHROPIC_API_KEY: 'abc'\n",
        "settings_env:\n  CANVAS_TOKEN: 'abc'\n",
        "settings_env:\n  CLAUDE_CODE_FLAG: true\n",
        "settings_env:\n  bad_lower: '1'\n",
    ):
        bad = tmp_path / "bad.yaml"
        bad.write_text(bad_yaml, encoding="utf-8")
        with pytest.raises(ValueError):
            load_settings_file(bad)


def test_gateway_egress_owner_reconciles_proxy_and_ca_env(tmp_path, capsys):
    settings_path = tmp_path / "settings.json"
    ca_cert = tmp_path / "containers" / "frontdoor-ca" / "ca.pem"
    cfg_file = tmp_path / "integration.yaml"
    cfg_file.write_text(
        f"gateway_url: http://127.0.0.1:9223\negress_ca_cert: {ca_cert}\n",
        encoding="utf-8",
    )
    base_args = [
        "--settings", str(settings_path),
        "--bin-dir", str(tmp_path / "bin"),
        "--integration-settings", str(cfg_file),
        "--only", "gateway-egress",
    ]
    assert claude_setup.main(["apply", *base_args, "--check"]) == 1
    assert claude_setup.main(["apply", *base_args]) == 0
    written = json.loads(settings_path.read_text(encoding="utf-8"))
    assert written["env"] == {
        "HTTP_PROXY": "http://127.0.0.1:9223",
        "HTTPS_PROXY": "http://127.0.0.1:9223",
        "ALL_PROXY": "http://127.0.0.1:9223",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "MACTRL_UCP_EGRESS_PROXY": "http://127.0.0.1:9223",
        "NODE_EXTRA_CA_CERTS": str(ca_cert),
    }
    assert claude_setup.main(["apply", *base_args, "--check"]) == 0
    assert claude_setup.main(["remove", *base_args]) == 0
    assert json.loads(settings_path.read_text(encoding="utf-8")).get("env", {}) == {}
    capsys.readouterr()
