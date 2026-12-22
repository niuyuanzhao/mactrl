"""Standalone Colab plugin manifest, Claude settings fragment, phases and commands."""

from __future__ import annotations

import json
import os
import plistlib
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

from mpcolab import account_cli, commands, manifest, mcp_server, phases
from mpcore.launchd import ServiceSpec
from mpcore.plugin_manifest import load_service_profile_yaml
from mpcore.process import ProcessResult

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


class _FakeLaunchctl:
    def __init__(self) -> None:
        self.jobs: dict[str, list[str]] = {}

    def __call__(self, argv):
        cmd = list(argv)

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


def test_claude_settings_fragment_and_wrapper_manifest_pure_data(capsys):
    frag = manifest.claude_settings_fragment()
    assert frag["owner"] == "colab"
    assert frag["permissions"]["allow"] == [mcp_server.PERMISSION_RULE]

    wm = manifest.wrapper_manifest()
    assert wm["name"] == "colab" and wm["package"] == "mpcolab"
    assert wm["mcp_servers"]["colab"]["command"] == "colab-multi-mcp"
    assert wm["launch_agents"][0]["service_suffix"] == "colab-keepalive"
    assert any(p["entrypoint"] == "mpcolab.phases:run_sync_phase" for p in wm["phases"])
    assert any(p["entrypoint"] == "mpcolab.phases:run_keepalive_phase" for p in wm["phases"])
    assert wm["claude_settings_fragment"] == frag

    assert account_cli.main(["--claude-fragment"]) == 0
    assert json.loads(capsys.readouterr().out) == frag
    assert account_cli.main(["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out) == wm


def test_colab_sync_fails_on_invalid_registry_when_present(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bad_registry = tmp_path / "bad-registry.json"
    bad_registry.write_text("{not-json")
    bad_registry.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COLAB_ACCOUNTS_FILE", str(bad_registry))
    profile = SimpleNamespace(services=[], machine=None)

    res = phases.run_sync_phase(profile, dry_run=False)
    assert res["status"] == "failed" and "registry" in res["message"].lower()
    assert commands.macctl_command(profile, "colab", ["--no-mcp"]) == 1
    assert commands.macctl_command(profile, "colab", ["--check"]) == 1
    capsys.readouterr()


def test_colab_standalone_commands_and_keepalive_launchd(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_claude = bindir / "claude"
    fake_claude.write_text(_FAKE_CLAUDE_MCP.format(python=sys.executable), encoding="utf-8")
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("COLAB_ACCOUNTS_FILE", raising=False)

    empty_profile = SimpleNamespace(services=[], machine=None, enabled_modules=[], service_modules={})
    assert phases.run_sync_phase(empty_profile, dry_run=False)["claude_fragment"]["owner"] == "colab"
    assert phases.run_keepalive_phase(empty_profile, dry_run=False)["status"] == "skipped"
    assert commands.macctl_command(empty_profile, "colab", ["--check"]) == 1
    assert commands.macctl_command(empty_profile, "colab", []) == 0
    assert commands.macctl_command(empty_profile, "colab", ["--check"]) == 0
    assert commands.macctl_command(empty_profile, "colab-keepalive", ["install"]) == 2
    assert commands.macctl_command(empty_profile, "colab", ["uninstall"]) == 0
    assert "colab" not in json.loads((home / ".claude.json").read_text())["mcpServers"]

    # Standalone keepalive LaunchAgent install/uninstall via mpcore.launchd.
    fake_launchd = _FakeLaunchctl()
    agents = tmp_path / "agents"
    spec = ServiceSpec.model_validate({
        "label": "org.macos-platform.colab-keepalive",
        "program_arguments": ["/opt/homebrew/bin/colab-keepalive", "run"],
        "plist_dir": str(agents),
        "start_interval": 240,
    })
    profile = SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        services=[spec],
        enabled_modules=["integrations"],
        service_modules={"org.macos-platform.colab-keepalive": "integrations"},
    )
    assert phases.install_keepalive_service(profile, check=True, runner=fake_launchd)[0] == "changed"
    assert commands.macctl_command(profile, "colab-keepalive", ["install"], runner=fake_launchd) == 0
    assert (agents / "org.macos-platform.colab-keepalive.plist").is_file()
    assert phases.install_keepalive_service(profile, runner=fake_launchd)[0] == "ok"
    assert commands.macctl_command(profile, "colab-keepalive", ["uninstall"], runner=fake_launchd) == 0
    assert not (agents / "org.macos-platform.colab-keepalive.plist").exists()
    capsys.readouterr()

    assert commands.macctl_command(empty_profile, "colab", ["--claude-fragment"]) == 0
    assert json.loads(capsys.readouterr().out)["owner"] == "colab"
    assert commands.macctl_command(empty_profile, "colab", ["--wrapper-manifest"]) == 0
    assert json.loads(capsys.readouterr().out)["name"] == "colab"


def test_colab_cli_sync_keepalive_and_no_script_collision_in_manifest(tmp_path: Path, monkeypatch, capsys) -> None:
    from mpcolab import keepalive_cli

    wm = manifest.wrapper_manifest()
    # Multiplexer script is named colab-multi-mcp (never colliding with upstream colab-cli-mcp),
    # so upstream colab-cli-mcp>=0.1.0 can be declared directly in requires.python cleanly.
    assert wm["mcp_servers"]["colab"]["command"] == "colab-multi-mcp"
    assert any("colab-cli-mcp" in req for req in wm["requires"]["python"])
    phases_by_name = {p["name"]: p for p in wm["phases"]}
    assert phases_by_name["colab"]["argv"] == ["colab-account", "sync", "--no-mcp"]
    assert phases_by_name["colab"]["dry_run_args"] == ["--dry-run"]
    assert phases_by_name["colab"]["json_args"] == ["--json"]
    assert phases_by_name["colab-keepalive"]["argv"] == ["colab-keepalive", "sync", "--profile", "{profile}"]
    assert phases_by_name["colab-keepalive"]["dry_run_args"] == ["--dry-run"]
    assert phases_by_name["colab-keepalive"]["json_args"] == ["--json"]

    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_claude = bindir / "claude"
    fake_claude.write_text(_FAKE_CLAUDE_MCP.format(python=sys.executable), encoding="utf-8")
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)
    settings_file = home / ".claude" / "settings.json"
    settings_file.write_text(json.dumps({"permissions": {"allow": ["foreign-rule"]}}), encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin:/bin")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("COLAB_ACCOUNTS_FILE", raising=False)

    # Fresh Mac with no slots configured: sync succeeds with warning (never exit 2)
    assert account_cli.main(["sync", "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["status"] == "changed" and any("connect" in w for w in dry["warnings"])
    assert account_cli.main(["--check"]) == 1
    capsys.readouterr()

    assert account_cli.main(["sync", "--json"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "changed"
    assert json.loads(settings_file.read_text(encoding="utf-8"))["permissions"]["allow"] == ["foreign-rule", "mcp__colab__*"]
    assert json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]["colab"]["command"].endswith("colab-multi-mcp")
    assert account_cli.main(["sync", "--no-mcp", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    # Uninstall removes only colab owned entries
    assert account_cli.main(["sync", "--uninstall", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "changed"
    assert json.loads(settings_file.read_text(encoding="utf-8"))["permissions"]["allow"] == ["foreign-rule"]
    assert "colab" not in json.loads((home / ".claude.json").read_text(encoding="utf-8"))["mcpServers"]

    # colab-keepalive sync skips gracefully when no registry exists (never exit 2)
    assert keepalive_cli.main(["sync", "--profile", "{profile}", "--json"]) == 0
    ka_skip = json.loads(capsys.readouterr().out)
    assert ka_skip["status"] == "skipped"

    # colab-keepalive install / status / uninstall with fake launchctl & profile YAML
    fake_launchd = _FakeLaunchctl()
    agents = tmp_path / "agents"
    profile_yaml = tmp_path / "profile.yaml"
    profile_yaml.write_text(
        "enabled_modules: [integrations]\n"
        "service_modules:\n"
        "  org.macos-platform.colab-keepalive: integrations\n"
        "services:\n"
        "  - label: org.macos-platform.colab-keepalive\n"
        "    program_arguments: [/usr/bin/true]\n"
        f"    plist_dir: {agents}\n"
        "    start_interval: 240\n",
        encoding="utf-8",
    )
    assert keepalive_cli.main(["install", "--profile", str(profile_yaml), "--json"], runner=fake_launchd) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "changed"
    assert (agents / "org.macos-platform.colab-keepalive.plist").is_file()
    assert keepalive_cli.main(["install", "--profile", str(profile_yaml), "--dry-run", "--json"], runner=fake_launchd) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert keepalive_cli.main(["uninstall", "--profile", str(profile_yaml), "--json"], runner=fake_launchd) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "changed"
    assert not (agents / "org.macos-platform.colab-keepalive.plist").exists()


def test_colab_keepalive_expands_templates_and_retires_legacy_before_bootstrap(tmp_path: Path, monkeypatch, capsys) -> None:
    from mpcolab import keepalive_cli

    home = tmp_path / "home"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)

    legacy_label = "com.local.colab-keepalive"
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

    fake_launchd = _TrackingLaunchctl()
    fake_launchd.jobs[f"gui/{os.getuid()}/{legacy_label}"] = ["/usr/bin/true"]

    profile_yaml = tmp_path / "profile.yaml"
    profile_yaml.write_text(
        "state_dir: '{home}/Library/Application Support/mactrl'\n"
        "enabled_modules: [integrations]\n"
        "service_modules:\n"
        "  org.macos-platform.colab-keepalive: integrations\n"
        "service_retired_labels:\n"
        "  org.macos-platform.colab-keepalive:\n"
        "    - com.local.colab-keepalive\n"
        "services:\n"
        "  - label: org.macos-platform.colab-keepalive\n"
        "    program_arguments:\n"
        "      - '{local_bin}/colab-keepalive'\n"
        "      - run\n"
        "    environment_variables:\n"
        "      STATE_DIR: '{state_dir}'\n"
        "    plist_dir: '{home}/Library/LaunchAgents'\n"
        "    start_interval: 240\n",
        encoding="utf-8",
    )

    loaded = load_service_profile_yaml(profile_yaml)
    assert loaded is not None
    spec = loaded.services[0]
    assert spec.plist_dir == str(agents)
    assert spec.program_arguments == [str(home / ".local" / "bin" / "colab-keepalive"), "run"]
    assert spec.environment_variables["STATE_DIR"] == str(home / "Library" / "Application Support" / "mactrl")
    assert loaded.service_retired_labels == {"org.macos-platform.colab-keepalive": [legacy_label]}

    assert keepalive_cli.main(["install", "--profile", str(profile_yaml), "--json"], runner=fake_launchd) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "changed"
    assert not (cwd / "{home}").exists()
    assert not legacy_plist.exists()
    assert (agents / "org.macos-platform.colab-keepalive.plist").is_file()
    bootout_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootout" and tgt.endswith(legacy_label))
    boot_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootstrap" and tgt == "org.macos-platform.colab-keepalive")
    assert bootout_idx < boot_idx


def test_colab_sync_claude_settings_preserves_0600_creates_0600_and_tightens_0644(tmp_path: Path) -> None:
    """D-25: mpcolab settings writer must never downgrade 0600 to 0644 and creates new files 0600."""
    fresh = tmp_path / "fresh" / "settings.json"
    status, _ = phases.sync_claude_settings(settings_path=fresh)
    assert status == "changed"
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600


def test_colab_default_keepalive_profile_and_deferred_legacy_guard(tmp_path: Path, monkeypatch) -> None:
    """D-34 & D-36: default_keepalive_profile includes env/retired labels; deferred legacy blocks replacement."""
    from mpcore import launchd as core_launchd

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    fallback = phases.default_keepalive_profile(plist_dir=tmp_path / "agents")
    spec = fallback.services[0]
    assert {"HOME", "LANG", "PATH"} <= set(spec.environment_variables)
    assert spec.environment_variables["HOME"] == str(home)
    assert fallback.service_retired_labels == {"org.macos-platform.colab-keepalive": ["com.local.colab-keepalive"]}

    agents = tmp_path / "agents"
    agents.mkdir()
    anchor = "/Applications/Workspace Host.app/Contents/MacOS/workspace-host"
    legacy_spec = ServiceSpec(
        label="com.local.colab-keepalive",
        program_arguments=[anchor, "--", "/usr/bin/true"],
        plist_dir=str(agents),
    )
    (agents / "com.local.colab-keepalive.plist").write_bytes(core_launchd.render_plist_bytes(legacy_spec))
    new_spec = ServiceSpec(
        label="org.macos-platform.colab-keepalive",
        program_arguments=[anchor, "--", "/usr/bin/true"],
        plist_dir=str(agents),
    )
    profile = SimpleNamespace(
        state_dir=str(tmp_path / "state"),
        services=[new_spec],
        enabled_modules=["integrations"],
        service_modules={"org.macos-platform.colab-keepalive": "integrations"},
        service_retired_labels={"org.macos-platform.colab-keepalive": ["com.local.colab-keepalive"]},
        host=SimpleNamespace(anchor=SimpleNamespace(executable=anchor)),
    )
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 700 if pid == 999 else 1)

    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[0] == "/bin/ps":
            return ProcessResult(argv=list(argv), returncode=0, stdout=b" 700 1 workspace-host\n 999 1 child\n",
                                 stderr=b"", timed_out=False, duration_ms=0.0)
        if argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/com.local.colab-keepalive"):
            return ProcessResult(argv=list(argv), returncode=0, stdout=b"state = running\npid = 700\n",
                                 stderr=b"", timed_out=False, duration_ms=0.0)
        return ProcessResult(argv=list(argv), returncode=113, stdout=b"", stderr=b"Could not find service",
                             timed_out=False, duration_ms=0.0)

    status, msg = phases.install_keepalive_service(profile, runner=runner, plist_dir=agents)
    assert status == "failed" and "com.local.colab-keepalive" in msg
    assert not any(cmd[:2] == ["/bin/launchctl", "bootstrap"] for cmd in calls)
    assert not (agents / "org.macos-platform.colab-keepalive.plist").exists()


    secret = tmp_path / "secret" / "settings.json"
    secret.parent.mkdir(parents=True)
    secret.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-secret"}}), encoding="utf-8")
    os.chmod(secret, 0o600)
    status2, _ = phases.sync_claude_settings(settings_path=secret)
    assert status2 == "changed"
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600
    assert (secret.parent / "settings.json.bak").is_file()

    loose = tmp_path / "loose" / "settings.json"
    loose.parent.mkdir(parents=True)
    loose.write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "sk-secret"}}), encoding="utf-8")
    os.chmod(loose, 0o644)
    status3, _ = phases.sync_claude_settings(settings_path=loose)
    assert status3 == "changed"
    mode_after = stat.S_IMODE(loose.stat().st_mode)
    assert mode_after == 0o600


def test_p0_02_colab_keepalive_resolves_from_slim_v2_workstation_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-02: load_service_profile_yaml + _resolve_keepalive_spec finds org.macos-platform.colab-keepalive in slim v2 profile."""
    import yaml

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    pkg_dir = Path(__file__).resolve().parents[1]
    assert (pkg_dir / "mactrl-plugin.yaml").is_file()
    profile_path = tmp_path / "workstation.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["integrations"],
            "plugins": [{"source": f"path:{pkg_dir}"}],
            "services": [],
        }),
        encoding="utf-8",
    )
    loaded = load_service_profile_yaml(profile_path)
    assert loaded is not None
    spec = phases._resolve_keepalive_spec(loaded)
    assert spec is not None
    assert spec.label == "org.macos-platform.colab-keepalive"
    assert loaded.service_modules["org.macos-platform.colab-keepalive"] == "integrations"
