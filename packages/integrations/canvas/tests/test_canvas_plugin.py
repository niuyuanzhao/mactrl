"""Standalone Canvas plugin manifest, Claude settings fragment, phases and commands."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from mpcanvas import cli, commands, guard_hook, manifest, mcp_server, phases

_FAKE_CLAUDE_MCP = """#!{python}
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
cfg = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
reg = Path(cfg) / ".claude.json" if cfg else Path(os.environ["HOME"]) / ".claude.json"
doc = json.loads(reg.read_text()) if reg.exists() else {{"mcpServers": {{}}}}
servers = doc.setdefault("mcpServers", {{}})
if args[:2] == ["mcp", "add-json"]:
    servers[args[2]] = json.loads(args[3])
    reg.write_text(json.dumps(doc))
elif args[:2] == ["mcp", "remove"]:
    servers.pop(args[2], None)
    reg.write_text(json.dumps(doc))
else:
    sys.exit(2)
"""


def test_claude_settings_fragment_and_wrapper_manifest_pure_data():
    frag = manifest.claude_settings_fragment()
    assert frag["owner"] == "canvas"
    assert frag["confirm_off"] is True
    assert frag["hooks"]["PreToolUse"]["matcher"] == guard_hook.HOOK_MATCHER
    assert frag["hooks"]["PreToolUse"]["command"] == "canvas-guard-hook"
    assert guard_hook.HOOK_MARKER in frag["markers"]
    assert all(m in frag["markers"] for m in guard_hook.LEGACY_HOOK_MARKERS)
    assert tuple(frag["permissions"]["allow"]) == mcp_server.READ_TOOL_RULES
    assert tuple(frag["permissions"]["ask"]) == mcp_server.WRITE_TOOL_RULES
    assert tuple(frag["permissions"]["deny"]) == guard_hook.DENY_PATH_RULES
    assert "PreToolUse" in frag["labels"] and "PreToolUse" in frag["why"] and "PreToolUse" in frag["risk_off"]

    custom = manifest.claude_settings_fragment(command_bin="/custom/bin/canvas-guard-hook")
    assert custom["hooks"]["PreToolUse"]["command"] == "/custom/bin/canvas-guard-hook"

    wm = manifest.wrapper_manifest()
    assert wm["name"] == "canvas" and wm["package"] == "mpcanvas"
    assert wm["mcp_servers"]["canvas"]["command"] == "canvas-mcp"
    assert any(p["entrypoint"] == "mpcanvas.phases:run_phase" for p in wm["phases"])
    assert any(c["entrypoint"] == "mpcanvas.commands:macctl_command" for c in wm["cli"]["commands"])
    assert wm["claude_settings_fragment"] == frag


def test_cli_flags_emit_claude_fragment_and_wrapper_manifest(kit):
    frag_proc = subprocess.run(
        [kit.python, "-B", "-m", "mpcanvas.cli", "--claude-fragment"],
        env=kit.env(), capture_output=True, text=True, timeout=30,
    )
    assert frag_proc.returncode == 0, frag_proc.stderr
    assert json.loads(frag_proc.stdout) == manifest.claude_settings_fragment()

    wm_proc = subprocess.run(
        [kit.python, "-B", "-m", "mpcanvas.cli", "--wrapper-manifest"],
        env=kit.env(), capture_output=True, text=True, timeout=30,
    )
    assert wm_proc.returncode == 0, wm_proc.stderr
    assert json.loads(wm_proc.stdout) == manifest.wrapper_manifest()

    assert cli.main(["--claude-fragment"]) == 0
    assert cli.main(["--wrapper-manifest"]) == 0


def test_standalone_phases_and_commands_with_fake_claude_cli(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(_FAKE_CLAUDE_MCP.format(python=sys.executable), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setenv("CANVAS_API_CONFIG_DIR", str(tmp_path / "canvas-store"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    profile = SimpleNamespace(services=[], machine=None)

    res = phases.run_phase(profile, dry_run=False)
    assert res["status"] == "ok"
    assert any("set-token" in w for w in res["warnings"])
    assert res["claude_fragment"]["owner"] == "canvas"

    applied: list[tuple[str, bool, bool]] = []

    def fake_apply(frag, check, uninstall):
        applied.append((frag["owner"], check, uninstall))
        return {"status": "changed", "actions": ["applied"]}

    assert commands.macctl_command(profile, "canvas", ["--check"], apply_fragment=fake_apply) == 1
    assert commands.macctl_command(profile, "canvas", ["sync"], apply_fragment=fake_apply) == 0
    assert json.loads((home / ".claude.json").read_text())["mcpServers"]["canvas"]["command"] == "canvas-mcp"
    assert commands.macctl_command(profile, "canvas", ["--check"]) == 0
    assert commands.macctl_command(profile, "canvas", ["uninstall"], apply_fragment=fake_apply) == 0
    assert "canvas" not in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert ("canvas", False, True) in applied
    capsys.readouterr()

    assert commands.macctl_command(profile, "canvas", ["--claude-fragment"]) == 0
    assert json.loads(capsys.readouterr().out)["owner"] == "canvas"
    assert commands.macctl_command(profile, "canvas", ["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "canvas"


def test_canvas_api_sync_reconciles_mcp_settings_site_and_preserves_foreign(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(_FAKE_CLAUDE_MCP.format(python=sys.executable), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    settings_file = home / ".claude" / "settings.json"
    foreign_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "foreign-hook"}]}
    settings_file.write_text(json.dumps({
        "permissions": {"allow": ["foreign-allow"], "ask": ["foreign-ask"], "deny": ["foreign-deny"]},
        "hooks": {"PreToolUse": [foreign_hook]},
        "model": "opus",
    }), encoding="utf-8")

    site_file = tmp_path / "site.json"
    site_file.write_text(json.dumps({"base_url": "https://canvas.example.edu", "allowed_hosts": ["canvas.example.edu"]}),
                         encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setenv("CANVAS_API_CONFIG_DIR", str(tmp_path / "canvas-store"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    # Dry-run without token is non-fatal and writes nothing
    assert cli.main(["sync", "--site-config", str(site_file), "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["status"] == "changed"
    assert any("set-token" in w for w in dry["warnings"])
    assert not (home / ".claude.json").exists()

    # Bare --check reports drift (exit 1)
    assert cli.main(["--check"]) == 1
    capsys.readouterr()

    # Real sync succeeds even without token (warning only) and preserves foreign entries
    assert cli.main(["sync", "--site-config", str(site_file), "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "changed"
    assert any("set-token" in w for w in applied["warnings"])

    mcp_doc = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert mcp_doc["mcpServers"]["canvas"]["command"] == "canvas-mcp"

    st_doc = json.loads(settings_file.read_text(encoding="utf-8"))
    assert "foreign-allow" in st_doc["permissions"]["allow"]
    assert all(r in st_doc["permissions"]["allow"] for r in manifest.READ_TOOL_RULES)
    assert "foreign-ask" in st_doc["permissions"]["ask"]
    assert all(r in st_doc["permissions"]["ask"] for r in manifest.WRITE_TOOL_RULES)
    assert "foreign-deny" in st_doc["permissions"]["deny"]
    assert all(r in st_doc["permissions"]["deny"] for r in guard_hook.DENY_PATH_RULES)
    assert foreign_hook in st_doc["hooks"]["PreToolUse"]
    assert any(h.get("matcher") == "Bash|Monitor" for h in st_doc["hooks"]["PreToolUse"])
    assert st_doc["model"] == "opus"

    # Unexpanded {canvas_site} placeholder is handled gracefully
    assert cli.main(["sync", "--site-config", "{canvas_site}", "--json"]) == 0
    idempotent = json.loads(capsys.readouterr().out)
    assert idempotent["status"] == "ok"
    assert cli.main(["sync", "--no-mcp", "--site-config", "{canvas_site}", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert cli.main(["--check"]) == 0
    capsys.readouterr()

    # Uninstall removes only Canvas entries and keeps foreign entries intact
    assert cli.main(["sync", "--uninstall", "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["status"] == "changed"
    assert "canvas" not in json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]
    st_after = json.loads(settings_file.read_text(encoding="utf-8"))
    assert st_after["permissions"]["allow"] == ["foreign-allow"]
    assert st_after["permissions"]["ask"] == ["foreign-ask"]
    assert st_after["permissions"]["deny"] == ["foreign-deny"]
    assert st_after["hooks"]["PreToolUse"] == [foreign_hook]

    # Verify manifest phase contract
    wm = manifest.wrapper_manifest()
    phase = wm["phases"][0]
    assert phase["argv"] == ["canvas-api", "sync", "--no-mcp", "--site-config", "{canvas_site}"]
    assert phase["dry_run_args"] == ["--dry-run"]
    assert phase["json_args"] == ["--json"]


def test_canvas_apply_site_config_calls_ensure_local(tmp_path: Path, monkeypatch) -> None:
    """S-59: apply_site_config calls mpcore.fs.ensure_local before reading site.json."""
    site = tmp_path / "site.json"
    site.write_text(json.dumps({"base_url": "https://canvas.example.edu", "allowed_hosts": []}), encoding="utf-8")
    hydrated: list[Path] = []
    monkeypatch.setattr(phases, "ensure_local", lambda path: hydrated.append(Path(path)) or False)
    status, _, warnings = phases.apply_site_config(site, config_dir=tmp_path / "cfg", check=True)
    assert hydrated == [site]
    assert status == "changed" and warnings == []



def test_canvas_sync_claude_settings_preserves_0600_creates_0600_and_tightens_0644(tmp_path: Path) -> None:
    """D-25: mpcanvas settings writer must never downgrade 0600 to 0644 and creates new files 0600."""
    # New settings.json gets 0600.
    fresh = tmp_path / "fresh" / "settings.json"
    status, _ = phases.sync_claude_settings(settings_path=fresh, guard_command="/bin/canvas-guard-hook")
    assert status == "changed"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600

    # Existing 0600 settings.json stays 0600 (never loosened to 0644).
    secret = tmp_path / "secret" / "settings.json"
    secret.parent.mkdir(parents=True)
    secret.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-secret"}}), encoding="utf-8")
    os.chmod(secret, 0o600)
    status2, _ = phases.sync_claude_settings(settings_path=secret, guard_command="/bin/canvas-guard-hook")
    assert status2 == "changed"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert (secret.parent / "settings.json.bak").is_file()

    # Existing loose 0644 settings.json is tightened (world bits stripped).
    loose = tmp_path / "loose" / "settings.json"
    loose.parent.mkdir(parents=True)
    loose.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-secret"}}), encoding="utf-8")
    os.chmod(loose, 0o644)
    status3, _ = phases.sync_claude_settings(settings_path=loose, guard_command="/bin/canvas-guard-hook")
    assert status3 == "changed"
    mode_after = stat.S_IMODE(loose.stat().st_mode)
    assert mode_after & 0o007 == 0 and mode_after <= 0o640

