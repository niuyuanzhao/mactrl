"""Unit tests for ``mpcore.claude_settings`` (shared settings transaction & MCP registration engine)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from mpcore.claude_settings import (
    SettingsDeclaration,
    SettingsReconciler,
    ValueRule,
    reconcile_mcp_registry,
    sync_settings_fragment,
)
from mpcore.process import ProcessResult


def test_sync_settings_fragment_preserves_foreign_hooks_and_tightens_mode(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Monitor",
                            "hooks": [
                                {"type": "command", "command": "/usr/local/bin/foreign-hook", "timeout": 5.0},
                                {"type": "command", "command": "old-canvas-guard-hook", "timeout": 5.0},
                            ],
                        }
                    ]
                },
                "permissions": {"allow": ["foreign-rule"]},
            }
        ),
        encoding="utf-8",
    )
    os.chmod(settings, 0o644)

    fragment = {
        "owner": "canvas",
        "title": "Canvas LMS",
        "hooks": {"PreToolUse": {"matcher": "Bash|Monitor", "command": "/opt/bin/canvas-guard-hook", "timeout": 10.0}},
        "markers": ["canvas-guard-hook"],
        "permissions": {"allow": ["mcp__canvas__canvas_get"], "deny": ["Read(~/.config/canvas-api/**)"]},
    }

    status, msgs = sync_settings_fragment(fragment, path=settings, check=True)
    assert status == "changed" and msgs
    assert stat.S_IMODE(settings.stat().st_mode) == 0o644

    status, _ = sync_settings_fragment(fragment, path=settings, check=False)
    assert status == "changed"
    assert stat.S_IMODE(settings.stat().st_mode) == 0o600
    assert (tmp_path / "settings.json.bak").is_file()
    doc = json.loads(settings.read_text(encoding="utf-8"))
    assert doc["permissions"]["allow"] == ["foreign-rule", "mcp__canvas__canvas_get"]
    assert doc["permissions"]["deny"] == ["Read(~/.config/canvas-api/**)"]
    commands = [h["command"] for group in doc["hooks"]["PreToolUse"] for h in group["hooks"]]
    assert "/usr/local/bin/foreign-hook" in commands
    assert "/opt/bin/canvas-guard-hook" in commands
    assert "old-canvas-guard-hook" not in commands

    assert sync_settings_fragment(fragment, path=settings, check=False) == ("ok", [])

    status, _ = sync_settings_fragment(fragment, path=settings, uninstall=True)
    assert status == "changed"
    after = json.loads(settings.read_text(encoding="utf-8"))
    assert after["permissions"]["allow"] == ["foreign-rule"]
    assert "deny" not in after["permissions"]
    after_cmds = [h["command"] for group in after["hooks"]["PreToolUse"] for h in group["hooks"]]
    assert after_cmds == ["/usr/local/bin/foreign-hook"]


def test_sync_settings_fragment_refuses_symlink_and_non_object(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)

    frag = {"owner": "colab", "permissions": {"allow": ["mcp__colab__*"]}}
    status, msgs = sync_settings_fragment(frag, path=link)
    assert status == "failed" and "regular file" in msgs[0]

    bad = tmp_path / "list.json"
    bad.write_text("[]", encoding="utf-8")
    status, msgs = sync_settings_fragment(frag, path=bad)
    assert status == "failed" and "JSON object" in msgs[0]


def test_settings_reconciler_refuses_outside_keys_without_replace(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"FOO": "custom"}}), encoding="utf-8")
    decl = SettingsDeclaration(owner="demo", values=(ValueRule(("env", "FOO"), "1"),))
    rec = SettingsReconciler(settings, (decl,))
    report = rec.apply()
    assert "demo" in report.errors and not report.written
    rec_replace = SettingsReconciler(settings, (decl,), replace=True)
    assert rec_replace.apply().written is True
    assert json.loads(settings.read_text(encoding="utf-8"))["env"]["FOO"] == "1"


def test_reconcile_mcp_registry_refuses_unmanaged_collision_and_tracks_ledger(tmp_path: Path) -> None:
    cfg = tmp_path / "claude-cfg"
    cfg.mkdir()
    reg_file = cfg / ".claude.json"
    reg_file.write_text(
        json.dumps({"mcpServers": {"manual": {"type": "stdio", "command": "user-bin", "args": []}}}),
        encoding="utf-8",
    )

    def fake_claude(argv: list[str] | tuple[str, ...]) -> ProcessResult:
        doc = json.loads(reg_file.read_text(encoding="utf-8"))
        servers = doc.setdefault("mcpServers", {})
        if argv[1:3] == ["mcp", "add-json"]:
            servers[argv[3]] = json.loads(argv[4])
            reg_file.write_text(json.dumps(doc), encoding="utf-8")
        elif argv[1:3] == ["mcp", "remove"]:
            servers.pop(argv[3], None)
            reg_file.write_text(json.dumps(doc), encoding="utf-8")
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=1.0)

    collision = reconcile_mcp_registry(
        {"manual": {"type": "stdio", "command": "other-bin", "args": []}},
        config_dir_path=cfg,
        runner=fake_claude,
    )
    assert collision["status"] == "failed" and not collision["verified"]
    assert json.loads(reg_file.read_text(encoding="utf-8"))["mcpServers"]["manual"]["command"] == "user-bin"

    installed = reconcile_mcp_registry(
        {"canvas": {"type": "stdio", "command": "canvas-mcp", "args": [], "env": {}, "purpose": "Canvas"}},
        config_dir_path=cfg,
        runner=fake_claude,
    )
    assert installed["status"] == "changed" and installed["verified"]
    assert installed["registered"] == ["canvas"]
    assert json.loads((cfg / "mcp-managed.json").read_text(encoding="utf-8")) == {"managed": ["canvas"]}

    removed = reconcile_mcp_registry({}, config_dir_path=cfg, runner=fake_claude)
    assert removed["status"] == "changed" and removed["verified"]
    assert removed["removed"] == ["canvas"]
    final_servers = json.loads(reg_file.read_text(encoding="utf-8"))["mcpServers"]
    assert "canvas" not in final_servers and "manual" in final_servers
