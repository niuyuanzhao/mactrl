"""Unit tests for mpcore.plugin_manifest, launchd profile helpers, fs app helpers, and process tree helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import mpcore
from mpcore.fs import find_app_bundle, strip_quarantine
from mpcore.launchd import DEFAULT_DAEMON_DIR, ServiceSpec, adapter_for_service, service_plist_dir
from mpcore.plugin_manifest import SCHEMA_VERSION, build_wrapper_manifest, phase_result_dict
from mpcore.process import (
    ProcessResult,
    TreeOwner,
    escaped_dependents,
    process_table,
    tmux_tree_owner,
    tree_descendants,
)


def _proc(argv: list[str], *, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=1.0,
    )


def test_mpcore_exports_plugin_manifest() -> None:
    assert "plugin_manifest" in mpcore.__all__


def test_build_wrapper_manifest_shapes() -> None:
    minimal = build_wrapper_manifest(
        name="demo",
        package="mpdemo",
        description="Demo plugin",
        binary="demo-ctl",
        module="mpdemo.cli",
    )
    assert minimal == {
        "schema_version": SCHEMA_VERSION,
        "name": "demo",
        "package": "mpdemo",
        "description": "Demo plugin",
        "cli": {
            "binary": "demo-ctl",
            "module": "mpdemo.cli",
            "commands": [],
        },
        "phases": [],
    }

    rich = build_wrapper_manifest(
        name="demo",
        package="mpdemo",
        description="Demo plugin",
        binary="demo-ctl",
        module="mpdemo.cli",
        phases=[{"name": "sync", "entrypoint": "mpdemo:sync", "kind": "step", "description": "Sync"}],
        commands={"run": {"entrypoint": "mpdemo:main", "usage": "demo-ctl run"}},
        inventory=[{"kind": "file", "path": "/tmp/demo"}],
        claude_fragment={"owner": "demo", "title": "Demo"},
        extra={"launch_agents": [{"label": "org.example.demo", "domain": "gui"}]},
    )
    assert rich["cli"]["commands"] == [{"name": "run", "entrypoint": "mpdemo:main", "usage": "demo-ctl run"}]
    assert rich["inventory"] == [{"kind": "file", "path": "/tmp/demo"}]
    assert rich["claude_settings_fragment"] == {"owner": "demo", "title": "Demo"}
    assert rich["launch_agents"] == [{"label": "org.example.demo", "domain": "gui"}]

    explicit = build_wrapper_manifest(
        name="demo",
        package="mpdemo",
        description="Demo plugin",
        binary="demo-ctl",
        module="mpdemo.cli",
        cli_commands=[{"name": "alpha", "entrypoint": "mpdemo:a", "usage": "demo-ctl alpha"}],
        commands={"ignored": {"entrypoint": "mpdemo:b", "usage": "demo-ctl ignored"}},
        wrapper_commands={"alpha": {"argv": ["demo-ctl", "alpha"], "when_installed": "demo-ctl"}},
        requires={
            "brew_formulae": ["jq"],
            "brew_casks": [],
            "python": ["demo>=0.1.0"],
            "python_checks": ["import mpdemo"],
        },
    )
    assert explicit["cli"]["commands"] == [{"name": "alpha", "entrypoint": "mpdemo:a", "usage": "demo-ctl alpha"}]
    assert explicit["commands"] == {"alpha": {"argv": ["demo-ctl", "alpha"], "when_installed": "demo-ctl"}}
    assert explicit["requires"] == {
        "brew_formulae": ["jq"],
        "python": ["demo>=0.1.0"],
        "python_checks": ["import mpdemo"],
    }


def test_phase_result_dict_normalizes_exit_codes_and_optional_fields() -> None:
    ok = phase_result_dict("sync", "ok", message="done", actions=["a"], warnings=["w"], details={"count": 2})
    assert ok == {
        "name": "sync",
        "status": "ok",
        "message": "done",
        "actions": ["a"],
        "warnings": ["w"],
        "exit_code": 0,
        "details": {"count": 2},
    }

    failed_default = phase_result_dict("sync", "failed", message="boom")
    assert failed_default["exit_code"] == 1

    failed_zero = phase_result_dict("sync", "failed", message="boom", exit_code=0)
    assert failed_zero["exit_code"] == 1

    failed_explicit = phase_result_dict("sync", "failed", message="usage", exit_code=2)
    assert failed_explicit["exit_code"] == 2

    compact = phase_result_dict(None, "changed", actions=["updated"])
    assert "name" not in compact
    assert "details" not in compact
    assert compact == {
        "status": "changed",
        "message": "",
        "actions": ["updated"],
        "warnings": [],
        "exit_code": 0,
    }


def test_service_plist_dir_and_adapter_for_service(tmp_path: Path) -> None:
    override = tmp_path / "override"
    state_dir = tmp_path / "state"
    spec_dir = tmp_path / "spec-dir"

    gui_spec = ServiceSpec(label="org.example.agent", program_arguments=["/usr/bin/true"])
    spec_with_dir = ServiceSpec(label="org.example.custom", program_arguments=["/usr/bin/true"], plist_dir=str(spec_dir))
    sys_spec = ServiceSpec(label="org.example.daemon", program_arguments=["/usr/bin/true"], domain="system")

    profile_with_state = SimpleNamespace(state_dir=str(state_dir))
    assert service_plist_dir(profile_with_state, gui_spec, override) == override.resolve()
    assert service_plist_dir(profile_with_state, spec_with_dir) == spec_dir.resolve()
    assert service_plist_dir(profile_with_state, sys_spec) == Path(DEFAULT_DAEMON_DIR).resolve()
    assert service_plist_dir(profile_with_state, gui_spec) == (state_dir / "launchd").resolve()
    assert service_plist_dir(SimpleNamespace(), gui_spec) == (Path.home() / "Library" / "LaunchAgents").resolve()

    disabled_spec = ServiceSpec(label="org.example.disabled", program_arguments=["/usr/bin/true"])
    profile = SimpleNamespace(
        state_dir=str(state_dir),
        enabled_modules=("core",),
        service_modules={
            "org.example.agent": "core",
            "org.example.disabled": "extra",
        },
        services=[gui_spec, disabled_spec],
        host=SimpleNamespace(anchor=SimpleNamespace(executable="/Applications/Anchor.app/Contents/MacOS/anchor")),
    )
    probe_calls: list[tuple[str, int]] = []

    def probe(label: str, pid: int) -> int:
        probe_calls.append((label, pid))
        return 0

    adapter, items = adapter_for_service(profile, "org.example.agent", dependents_probe=probe)
    assert adapter.domain.startswith("gui/")
    assert [item.id for item in items] == ["org.example.agent"]
    assert items[0].desired_state.plist_dir == str((state_dir / "launchd").resolve())

    adapter_from_spec, items_from_spec = adapter_for_service(profile, gui_spec, plist_dir=override)
    assert [item.id for item in items_from_spec] == ["org.example.agent"]
    assert items_from_spec[0].desired_state.plist_dir == str(override.resolve())
    assert adapter_from_spec._plist_dir == override.resolve()

    with pytest.raises(LookupError):
        adapter_for_service(profile, "org.example.disabled")


def test_find_app_bundle_and_strip_quarantine(tmp_path: Path) -> None:
    nested = tmp_path / "level1" / "level2"
    nested.mkdir(parents=True)
    app = nested / "Sample.app"
    (app / "Contents").mkdir(parents=True)
    link = tmp_path / "Alias.app"
    link.symlink_to(app)

    assert find_app_bundle(tmp_path, "*.app") == app
    assert find_app_bundle(tmp_path, "Sample.app", max_depth=2) is None
    assert find_app_bundle(tmp_path, "Missing.app") is None

    calls: list[list[str]] = []

    def clean_runner(argv):
        calls.append(list(argv))
        return _proc(list(argv), stdout=b"com.apple.provenance\n")

    assert strip_quarantine(app, runner=clean_runner) == (True, "")
    assert len(calls) == 2

    calls.clear()

    def quarantined_runner(argv):
        calls.append(list(argv))
        if argv[1] == "-dr":
            return _proc(list(argv), returncode=0)
        return _proc(list(argv), stdout=b"com.apple.quarantine\n")

    assert strip_quarantine(app, runner=quarantined_runner) == (True, "")
    assert calls[-1] == ["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(app)]

    def failing_runner(argv):
        if argv[1] == "-dr":
            return _proc(list(argv), returncode=1, stderr=b"Operation not permitted\n")
        return _proc(list(argv), stdout=b"com.apple.quarantine\n")

    assert strip_quarantine(app, runner=failing_runner) == (False, "Operation not permitted")


def test_process_table_descendants_escaped_and_tmux_owner() -> None:
    ps_output = b"  10 1 /usr/local/bin/anchor\n  20 10 /bin/zsh\n  30 20 /usr/bin/python3\n  40 1 /opt/homebrew/bin/tmux\n  bad line\n"
    table = process_table(runner=lambda argv: _proc(list(argv), stdout=ps_output))
    assert table == {
        10: (1, "/usr/local/bin/anchor"),
        20: (10, "/bin/zsh"),
        30: (20, "/usr/bin/python3"),
        40: (1, "/opt/homebrew/bin/tmux"),
    }

    with pytest.raises(RuntimeError):
        process_table(runner=lambda argv: _proc(list(argv), returncode=1))

    assert sorted(tree_descendants(10, table)) == [(20, "zsh"), (30, "python3")]

    resp = {10: 10, 20: 10, 30: 10, 40: 10}
    assert escaped_dependents(10, table, responsible=resp.get) == [(40, "tmux")]

    assert tmux_tree_owner(None, [10]) == TreeOwner("none")
    assert tmux_tree_owner(40, [10], responsible=resp.get, table=table) == TreeOwner("anchored", 10)
    assert tmux_tree_owner(40, [99], responsible=lambda _pid: 20, table=table) == TreeOwner("unanchored", 20, "zsh")


def test_load_service_profile_yaml_expands_templates_and_retired_labels(tmp_path: Path) -> None:
    from mpcore.plugin_manifest import load_service_profile_yaml

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    profile_file = tmp_path / "profiles" / "workstation.yaml"
    profile_file.parent.mkdir()
    profile_file.write_text(
        'state_dir: "~/Library/Application Support/mactrl"\n'
        'cache_dir: "~/Library/Caches/mactrl"\n'
        "enabled_modules: [integrations]\n"
        "services:\n"
        "  - label: org.macos-platform.colab-keepalive\n"
        '    program_arguments: ["{home}/Applications/Workspace Host.app/Contents/MacOS/workspace-host", "--once", "--", "{local_bin}/colab-keepalive", "run"]\n'
        '    plist_dir: "{home}/Library/LaunchAgents"\n'
        '    watch_paths: ["{state_dir}/containers/gateway/.yolonot/sessions"]\n'
        '    environment_variables:\n'
        '      HOME: "{home}"\n'
        '      DOCKER_DATA_ROOT: "{state_dir}/containers"\n'
        '      MACTRL_BREW: "{brew_prefix}"\n'
        "service_modules:\n"
        "  org.macos-platform.colab-keepalive: integrations\n"
        "service_retired_labels:\n"
        "  org.macos-platform.colab-keepalive:\n"
        "    - com.local.colab-keepalive\n",
        encoding="utf-8",
    )
    loaded = load_service_profile_yaml(
        profile_file,
        env={"HOME": str(fake_home), "MACTRL_BREW_PREFIX": "/opt/homebrew"},
    )
    assert loaded is not None
    assert len(loaded.services) == 1
    svc = loaded.services[0]
    assert svc.plist_dir == str(fake_home / "Library/LaunchAgents")
    assert svc.program_arguments[0] == str(fake_home / "Applications/Workspace Host.app/Contents/MacOS/workspace-host")
    assert svc.program_arguments[3] == str(fake_home / ".local/bin/colab-keepalive")
    assert svc.watch_paths == [str(fake_home / "Library/Application Support/mactrl/containers/gateway/.yolonot/sessions")]
    assert svc.environment_variables["DOCKER_DATA_ROOT"] == str(fake_home / "Library/Application Support/mactrl/containers")
    assert svc.environment_variables["MACTRL_BREW"] == "/opt/homebrew"
    assert loaded.service_retired_labels == {"org.macos-platform.colab-keepalive": ["com.local.colab-keepalive"]}


def test_retire_legacy_services_boots_out_and_removes_unmanaged_plists(tmp_path: Path) -> None:
    from mpcore.launchd import LaunchdAdapter, retire_legacy_services

    plist_dir = tmp_path / "LaunchAgents"
    plist_dir.mkdir()
    corrupt_plist = plist_dir / "com.local.codeserver.plist"
    corrupt_plist.write_text("<not valid xml", encoding="utf-8")
    loaded: set[str] = {"com.local.codeserver", "com.local.only-loaded"}
    calls: list[list[str]] = []

    def fake_runner(argv):
        cmd = list(argv)
        calls.append(cmd)
        if cmd[1] == "print":
            label = cmd[2].split("/", 2)[-1]
            if label in loaded:
                return _proc(cmd, stdout=b"state = running\npid = 123\n")
            return _proc(cmd, returncode=3, stderr=b"Could not find service")
        if cmd[1] == "bootout":
            label = cmd[2].split("/", 2)[-1]
            loaded.discard(label)
            return _proc(cmd)
        return _proc(cmd)

    adapter = LaunchdAdapter(
        plist_dir,
        runner=fake_runner,
        managed_labels=["org.macos-platform.codeserver"],
        sleep=lambda _: None,
    )
    planned = retire_legacy_services(
        adapter,
        ["com.local.codeserver", "com.local.only-loaded", "com.local.absent"],
        dry_run=True,
    )
    assert planned == ["com.local.codeserver", "com.local.only-loaded"]
    assert corrupt_plist.exists() and "com.local.codeserver" in loaded

    acted = retire_legacy_services(
        adapter,
        ["com.local.codeserver", "com.local.only-loaded", "com.local.absent"],
        dry_run=False,
    )
    assert acted == ["com.local.codeserver", "com.local.only-loaded"]
    assert not corrupt_plist.exists()
    assert not loaded


def test_claude_lock_helpers_and_mode_preserve_or_tighten(tmp_path: Path) -> None:
    """D-25: shared lock paths and preserve-or-tighten mode helper work across CLI and fallback paths."""
    import os
    import stat

    from mpcore.plugin_manifest import (
        claude_mcp_lock_path,
        claude_settings_lock_path,
        preserve_or_tighten_mode,
        sync_claude_mcp_entry,
        write_claude_json_locked,
    )

    home = tmp_path / "home"
    home.mkdir()
    assert claude_mcp_lock_path(home=home) == (home / ".claude" / ".mp-mcp.lock").absolute()
    cfg = tmp_path / "cfg"
    assert claude_mcp_lock_path(config_dir=cfg) == (cfg / ".mp-mcp.lock").absolute()
    assert claude_mcp_lock_path(env={"HOME": str(home)}) == (home / ".claude" / ".mp-mcp.lock").absolute()
    assert claude_mcp_lock_path(env={"HOME": str(home), "CLAUDE_CONFIG_DIR": str(cfg)}) == (cfg / ".mp-mcp.lock").absolute()

    settings_file = home / ".claude" / "settings.json"
    assert claude_settings_lock_path(settings_file) == home / ".claude" / ".settings.json.lock"

    # preserve_or_tighten_mode: missing -> 0600; 0600 -> 0600; 0640 -> 0600; 0644 -> 0600; 0666 -> 0600; 0400 -> 0400.
    assert preserve_or_tighten_mode(settings_file) == 0o600
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text("{}", encoding="utf-8")
    for initial, expected in ((0o600, 0o600), (0o640, 0o600), (0o644, 0o600), (0o666, 0o600), (0o400, 0o400)):
        os.chmod(settings_file, initial)
        assert preserve_or_tighten_mode(settings_file) == expected

    os.chmod(settings_file, 0o644)
    write_claude_json_locked(settings_file, {"env": {"TOKEN": "x"}}, backup=True)
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
    assert (settings_file.parent / "settings.json.bak").is_file()

    # sync_claude_mcp_entry acquires claude_mcp_lock_path in BOTH CLI mode and fallback mode.
    cli_lock = claude_mcp_lock_path(env={"HOME": str(home)})
    assert not cli_lock.exists()
    seen_cli: list[list[str]] = []

    def fake_cli(argv):
        seen_cli.append(list(argv))
        assert cli_lock.exists(), "CLI path must hold the shared .mp-mcp.lock"
        return _proc(list(argv))

    status, _ = sync_claude_mcp_entry(
        server_name="demo",
        mcp_spec={"type": "stdio", "command": "demo-mcp", "args": [], "env": {}},
        runner=fake_cli,
        env={"HOME": str(home)},
    )
    assert status == "changed" and seen_cli and cli_lock.exists()

    # Fallback mode (no claude binary) uses the identical lock path and creates 0600 .claude.json.
    fb_home = tmp_path / "fb-home"
    fb_home.mkdir()
    fb_lock = claude_mcp_lock_path(env={"HOME": str(fb_home)})
    status_fb, _ = sync_claude_mcp_entry(
        server_name="demo",
        mcp_spec={"type": "stdio", "command": "demo-mcp", "args": [], "env": {}},
        claude_bin="/nonexistent/claude",
        env={"HOME": str(fb_home)},
    )
    assert status_fb == "changed"
    assert fb_lock.exists()
    assert not list(fb_home.glob("..claude.json.*.lock"))
    assert stat.S_IMODE((fb_home / ".claude.json").stat().st_mode) == 0o600


def test_load_service_profile_yaml_merges_slim_v2_workstation_plugins(tmp_path: Path) -> None:
    """P0-02: load_service_profile_yaml resolves all 13 services from slimmed v2 workstation.yaml."""
    from mpcore.plugin_manifest import load_service_profile_yaml

    rewrite_root = Path(__file__).resolve().parents[4]
    ws_profile = rewrite_root / "config-private" / "profiles" / "workstation.yaml"
    platform_root = rewrite_root / "platform"
    if not ws_profile.is_file():
        pytest.skip("config-private/profiles/workstation.yaml not present")

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    loaded = load_service_profile_yaml(
        ws_profile,
        env={
            "HOME": str(fake_home),
            "MACTRL_BREW_PREFIX": "/opt/homebrew",
            "MACTRL_SOURCE_DIR": str(platform_root),
        },
    )
    assert loaded is not None
    expected_labels = {
        "org.macos-platform.frontdoor-autorecover",
        "org.macos-platform.cpa-overrides",
        "org.macos-platform.workspace",
        "org.macos-platform.codeserver",
        "org.macos-platform.tmux",
        "org.macos-platform.tmux-keeper",
        "org.macos-platform.yolonot-keep-approvals",
        "org.macos-platform.vpnbox",
        "org.macos-platform.lanproxy",
        "org.macos-platform.colab-keepalive",
        "org.macos-platform.rime-rerank",
        "org.macos-platform.tailscaled",
        "org.macos-platform.sshd",
    }
    by_label = {svc.label: svc for svc in loaded.services}
    assert set(by_label) == expected_labels
    assert loaded.config_dir == str(ws_profile.parent.resolve())
    assert loaded.anchor_executable == str(fake_home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host")
    assert loaded.plugins_vars["claude-workspace"]["workspace_port"] == "8850"
    assert loaded.service_modules["org.macos-platform.workspace"] == "workspace-cutover"
    assert loaded.service_modules["org.macos-platform.codeserver"] == "codeserver"
    assert loaded.service_modules["org.macos-platform.colab-keepalive"] == "integrations"
    assert loaded.service_modules["org.macos-platform.lanproxy"] == "lanproxy"
    assert loaded.service_modules["org.macos-platform.cpa-overrides"] == "gateway-cutover"
    assert loaded.service_modules["org.macos-platform.rime-rerank"] == "rime"

    # Every GUI service has expanded templates and canonical MACTRL_STATE_DIR injected.
    expected_state = str(fake_home / "Library" / "Application Support" / "mactrl")
    for label, svc in by_label.items():
        for arg in svc.program_arguments:
            assert "{" not in arg and "}" not in arg, f"Unexpanded template in {label}: {arg}"
        if svc.domain == "gui":
            assert svc.environment_variables.get("MACTRL_STATE_DIR") == expected_state
            assert svc.environment_variables.get("MACTRL_CONFIG_DIR") == str(ws_profile.parent.resolve())
        else:
            assert "MACTRL_STATE_DIR" not in svc.environment_variables

    # Also verify discovery works WITHOUT MACTRL_SOURCE_DIR when cloned under <cache>/plugins/<owner>__<repo>.
    loaded_without_env = load_service_profile_yaml(
        ws_profile,
        env={"HOME": str(fake_home), "MACTRL_BREW_PREFIX": "/opt/homebrew"},
    )
    assert loaded_without_env is not None
    assert {svc.label for svc in loaded_without_env.services} == expected_labels




def test_text_files_argv_selects_exactly_one_pid_or_user() -> None:
    from mpcore.process import LSOF, text_files_argv

    assert text_files_argv(pid=42) == [LSOF, "-a", "-p", "42", "-n", "-P", "-d", "txt", "-F", "pin"]
    assert text_files_argv(uid=501) == [LSOF, "-a", "-u", "501", "-n", "-P", "-d", "txt", "-F", "pin"]
    for bad in ({}, {"pid": 1, "uid": 2}):
        with pytest.raises(ValueError):
            text_files_argv(**bad)


def test_parse_text_files_keeps_image_first_with_inodes_per_process() -> None:
    from mpcore.process import parse_text_files

    output = (
        b"ndangling-before-any-process\n"
        b"p10\nftxt\ni111\nn/u/cpython-3.15.2/bin/python3.15\nftxt\ni112\nn/u/cpython-3.15.2/lib/x.so\n"
        b"p20\nftxt\nn/bin/zsh\n"
        b"p30\n"
    )
    assert parse_text_files(output) == {
        10: [("/u/cpython-3.15.2/bin/python3.15", 111), ("/u/cpython-3.15.2/lib/x.so", 112)],
        20: [("/bin/zsh", None)],
        30: [],
    }
    # `-F n` style records (no inode, no fd field) parse the same way.
    assert parse_text_files("p7\nn/a\nn/b\n") == {7: [("/a", None), ("/b", None)]}
