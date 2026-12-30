"""Tests for standalone CLI profile loading, service matching, restart argv, template expansion, and ios-voice."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from mpcore.launchd import ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult
from mpworkspace import __main__ as main_mod
from mpworkspace import commands, manifest
from mpworkspace.control_panel.settings import ControlPanelSettings, expand_bundle_templates, settings_from_config


def _proc(argv, rc: int = 0, stdout: bytes = b"", stderr: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=rc,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=1.0,
    )


class _FakeLaunchctl:
    def __init__(self, *, loaded: bool = True, running: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.loaded = loaded
        self.running = running

    def __call__(self, argv):
        cmd = list(argv)
        self.calls.append(cmd)
        if cmd[1:2] == ["print"]:
            if not self.loaded:
                return _proc(cmd, rc=113, stderr=b"Could not find service in domain")
            body = b"state = running\n\tpid = 7777\n" if self.running else b"state = not running\n"
            return _proc(cmd, stdout=body)
        if cmd[1:2] == ["bootstrap"]:
            self.loaded = True
            self.running = True
        if cmd[1:2] == ["bootout"]:
            self.loaded = False
            self.running = False
        return _proc(cmd)


def _write_standalone_profile(tmp_path: Path, *, use_console_script: bool = True) -> tuple[Path, Path, Path]:
    """Create a profile YAML using template variables + sibling host/host.yaml + codeserver settings."""
    profile_dir = tmp_path / "profiles"
    host_dir = tmp_path / "host"
    codeserver_dir = host_dir / "codeserver"
    agents_dir = tmp_path / "LaunchAgents"
    for d in (profile_dir, codeserver_dir, agents_dir):
        d.mkdir(parents=True, exist_ok=True)

    cs_settings = codeserver_dir / "codeserver.yaml"
    cs_settings.write_text("version: 4.100.0\nsha256: " + "a" * 64 + "\nbind_addr: 127.0.0.1:19191\n", encoding="utf-8")

    host_yaml = host_dir / "host.yaml"
    host_yaml.write_text(
        yaml.safe_dump({
            "anchor": {
                "app_path": "{home}/Applications/Workspace Host.app",
                "executable_name": "workspace-host",
            },
            "codeserver_settings": "codeserver/codeserver.yaml",
        }),
        encoding="utf-8",
    )

    ws_cmd = (
        ["{local_bin}/claude-workspace"]
        if use_console_script
        else ["{brew_prefix}/bin/python3", "-m", "mpworkspace"]
    )
    ws_args = [
        "{home}/Applications/Workspace Host.app/Contents/MacOS/workspace-host",
        "--",
        *ws_cmd,
        "--port=18850",
        "--state-dir={state_dir}/workspace",
        "--cache-dir={cache_dir}/workspace",
        "--password-file={profile_dir}/pw",
    ]
    cs_args = [
        "{home}/Applications/Workspace Host.app/Contents/MacOS/workspace-host",
        "--",
        "{local_bin}/python3",
        "-m",
        "mpworkspace.codeserver.codeserver_agent",
    ]
    profile_path = profile_dir / "workstation.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": "{home}/state-root",
            "cache_dir": "{home}/cache-root",
            "machine": {"host_dir": "../host"},
            "services": [
                {
                    "label": "org.macos-platform.workspace",
                    "program_arguments": ws_args,
                    "keep_alive": True,
                    "plist_dir": str(agents_dir),
                },
                {
                    "label": "org.macos-platform.codeserver",
                    "program_arguments": cs_args,
                    "keep_alive": True,
                    "plist_dir": str(agents_dir),
                },
            ],
        }),
        encoding="utf-8",
    )
    return profile_path, agents_dir, cs_settings


def test_load_profile_lite_expands_templates_and_loads_host_yaml(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("MACOS_PLATFORM_BREW_PREFIX", "/opt/testbrew")
    profile_path, _, _ = _write_standalone_profile(tmp_path, use_console_script=True)

    loaded = commands._load_profile_lite(profile_path)
    assert loaded is not None
    assert loaded.state_dir == str(fake_home / "state-root")
    assert loaded.cache_dir == str(fake_home / "cache-root")
    assert len(loaded.services) == 2

    ws = commands.workspace_service(loaded)
    assert ws.label == "org.macos-platform.workspace"
    assert f"{fake_home}/.local/bin/claude-workspace" in ws.program_arguments
    assert commands.service_flag(ws, "port") == "18850"
    assert commands.service_flag(ws, "state-dir") == f"{fake_home}/state-root/workspace"
    assert commands.service_flag(ws, "cache-dir") == f"{fake_home}/cache-root/workspace"
    assert commands.service_flag(ws, "password-file") == str(profile_path.parent / "pw")

    assert loaded.machine.host_dir == str((tmp_path / "host").resolve())
    assert loaded.host is not None
    assert loaded.host.codeserver_settings == "codeserver/codeserver.yaml"
    assert loaded.host.anchor.executable == fake_home / "Applications/Workspace Host.app/Contents/MacOS/workspace-host"


def test_load_profile_lite_env_precedence_mactrl_over_macctl(tmp_path: Path, monkeypatch) -> None:
    p1 = tmp_path / "one.yaml"
    p2 = tmp_path / "two.yaml"
    p1.write_text("state_dir: /tmp/one\ncache_dir: /tmp/c1\nservices: []\n", encoding="utf-8")
    p2.write_text("state_dir: /tmp/two\ncache_dir: /tmp/c2\nservices: []\n", encoding="utf-8")

    monkeypatch.setenv("MACTRL_PROFILE", str(p1))
    monkeypatch.setenv("MACCTL_PROFILE", str(p2))
    assert commands._load_profile_lite(None).state_dir == "/tmp/one"

    monkeypatch.delenv("MACTRL_PROFILE")
    assert commands._load_profile_lite(None).state_dir == "/tmp/two"

    monkeypatch.delenv("MACCTL_PROFILE")
    assert commands._load_profile_lite(None) is None


def test_runs_workspace_matches_console_script_and_module_flag() -> None:
    console_spec = ServiceSpec(
        label="org.example.ws1",
        program_arguments=["/app/anchor", "--", "/opt/home/u/.local/bin/claude-workspace", "--port=8850"],
    )
    bare_console_spec = ServiceSpec(
        label="org.example.ws2",
        program_arguments=["claude-workspace", "--port", "8851"],
    )
    module_spec = ServiceSpec(
        label="org.example.ws3",
        program_arguments=["/usr/bin/python3", "-m", "mpworkspace", "--port=8852"],
    )
    other_spec = ServiceSpec(
        label="org.example.other",
        program_arguments=["/usr/bin/python3", "-m", "mpworkspace.codeserver.codeserver_agent"],
    )
    for spec in (console_spec, bare_console_spec, module_spec):
        assert commands.workspace_service(SimpleNamespace(services=[other_spec, spec])) is spec
    with pytest.raises(LookupError, match="found 0"):
        commands.workspace_service(SimpleNamespace(services=[other_spec]))
    assert commands.service_flag(console_spec, "port") == "8850"
    assert commands.service_flag(bare_console_spec, "port") == "8851"
    assert commands.service_flag(module_spec, "port") == "8852"


def test_main_loads_profile_for_workspace_and_codeserver(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    profile_path, agents_dir, cs_settings = _write_standalone_profile(tmp_path, use_console_script=True)
    loaded = commands._load_profile_lite(profile_path)
    ws_spec = commands.workspace_service(loaded)
    (agents_dir / f"{ws_spec.label}.plist").write_bytes(render_plist_bytes(ws_spec))
    (profile_path.parent / "pw").write_text("scrypt:x", encoding="utf-8")

    # workspace-ctl workspace --profile <path> status
    launchctl = _FakeLaunchctl()
    out = io.StringIO()
    code = commands.main(
        ["workspace", "--profile", str(profile_path), "status"],
        runner=launchctl,
        out=out,
        probe=lambda port: port in {18850, 18853},
    )
    assert code == 0, out.getvalue()
    assert "org.macos-platform.workspace" in out.getvalue()
    assert "running pid 7777" in out.getvalue()
    assert "local        : yes  http://127.0.0.1:18850/" in out.getvalue()

    # workspace-ctl codeserver install --profile <path> --settings <settings> reconciles LaunchAgent & checks port
    from mpworkspace import codeserver as cs_mod
    from mpworkspace.codeserver.codeserver_install import InstallResult

    monkeypatch.setattr(
        cs_mod,
        "install",
        lambda *a, **kw: InstallResult(
            version="4.100.0",
            downloaded=False,
            flipped=True,
            config_written=False,
            settings_seeded=False,
            pruned=[],
            notes=[],
        ),
    )
    cs_launchctl = _FakeLaunchctl(loaded=False, running=False)
    probed: list[int] = []
    cs_out = io.StringIO()
    cs_code = commands.main(
        ["codeserver", "install", "--profile", str(profile_path), "--settings", str(cs_settings)],
        runner=cs_launchctl,
        out=cs_out,
        probe=lambda port: (probed.append(port), True)[1],
    )
    assert cs_code == 0, cs_out.getvalue()
    assert (agents_dir / "org.macos-platform.codeserver.plist").is_file()
    assert any(call[1:2] == ["bootstrap"] for call in cs_launchctl.calls)
    assert 19191 in probed

    # Second run when plist is already reconciled still restarts the anchored agent via SIGHUP and probes the port.
    cs_launchctl2 = _FakeLaunchctl(loaded=True, running=True)
    probed2: list[int] = []
    cs_out2 = io.StringIO()
    cs_code2 = commands.main(
        ["codeserver", "install", "--profile", str(profile_path), "--settings", str(cs_settings)],
        runner=cs_launchctl2,
        out=cs_out2,
        probe=lambda port: (probed2.append(port), True)[1],
    )
    assert cs_code2 == 0, cs_out2.getvalue()
    assert any(call[1:3] == ["kill", "SIGHUP"] for call in cs_launchctl2.calls)
    assert 19191 in probed2


def test_control_panel_restart_targets_docker_bin_and_mactrl(tmp_path: Path) -> None:
    stacks = tmp_path / "stacks.yaml"
    profile = tmp_path / "workstation.yaml"

    # docker_bin + docker_config takes precedence over mactrl/macctl
    s_docker = ControlPanelSettings.model_validate({
        "gateway": {
            "docker_bin": "/opt/home/u/.local/bin/mactrl-docker",
            "docker_config": str(stacks),
            "mactrl": "/opt/homebrew/bin/mactrl",
            "mactrl_profile": str(profile),
        }
    })
    assert s_docker.restart_targets()["ucp"].argv == [
        "/opt/home/u/.local/bin/mactrl-docker", "--config", str(stacks), "up", "gateway",
    ]

    # mactrl + mactrl_profile constructs `mactrl run --profile <p> docker up gateway`
    s_mactrl = ControlPanelSettings.model_validate({
        "gateway": {
            "mactrl": "/opt/homebrew/bin/mactrl",
            "mactrl_profile": str(profile),
        }
    })
    assert s_mactrl.restart_targets()["ucp"].argv == [
        "/opt/homebrew/bin/mactrl", "run", "--profile", str(profile), "docker", "up", "gateway",
    ]

    # Legacy macctl + macctl_profile also constructs `macctl run --profile <p> docker up gateway`
    s_macctl = ControlPanelSettings.model_validate({
        "gateway": {
            "macctl": "/opt/homebrew/bin/macctl",
            "macctl_profile": str(profile),
        }
    })
    assert s_macctl.restart_targets()["ucp"].argv == [
        "/opt/homebrew/bin/macctl", "run", "--profile", str(profile), "docker", "up", "gateway",
    ]


def test_bundle_settings_template_expansion_in_main_and_control_panel(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    cfg_dir = tmp_path / "config-root"
    state_dir = tmp_path / "state-root"
    for d in (fake_home, cfg_dir, state_dir):
        d.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    bundles_yaml = cfg_dir / "workspace-bundles.yaml"
    bundles_yaml.write_text(
        yaml.safe_dump({
            "control-panel": {
                "gateway": {
                    "docker_bin": "{home}/.local/bin/mactrl-docker",
                    "docker_config": "{config_dir}/../containers/stacks.yaml",
                },
                "hosts": {"hosts_file": "{state_dir}/hosts.yaml"},
            },
            "knowledge": {"vault_dir": "{home}/Documents/KnowledgeVault"},
        }),
        encoding="utf-8",
    )

    loaded = main_mod.load_bundle_settings(bundles_yaml, state_dir=state_dir)
    assert loaded["control-panel"]["gateway"]["docker_bin"] == f"{fake_home}/.local/bin/mactrl-docker"
    assert loaded["control-panel"]["gateway"]["docker_config"] == f"{cfg_dir.resolve()}/../containers/stacks.yaml"
    assert loaded["control-panel"]["hosts"]["hosts_file"] == f"{state_dir}/hosts.yaml"
    assert loaded["knowledge"]["vault_dir"] == f"{fake_home}/Documents/KnowledgeVault"

    # Direct settings_from_config also expands {home}, {config_dir}, {state_dir}
    fake_cfg = SimpleNamespace(
        state_dir=state_dir,
        bundle_settings_dir=cfg_dir,
        bundle_settings={
            "control-panel": {
                "gateway": {
                    "mactrl": "{home}/bin/mactrl",
                    "mactrl_profile": "{config_dir}/profile.yaml",
                },
                "hosts": {"hosts_file": "{state_dir}/hosts.yaml"},
            }
        },
    )
    cp = settings_from_config(fake_cfg)
    assert cp.gateway.mactrl == f"{fake_home}/bin/mactrl"
    assert cp.gateway.mactrl_profile == cfg_dir / "profile.yaml"
    assert cp.hosts.hosts_file == state_dir / "hosts.yaml"
    assert expand_bundle_templates("{home}/{config_dir}/{state_dir}", home=fake_home, config_dir=cfg_dir,
                                   state_dir=state_dir) == f"{fake_home}/{cfg_dir}/{state_dir}"


def test_ios_voice_command_and_manifest_wiring(tmp_path: Path, monkeypatch) -> None:
    script = tmp_path / "build-ios-voice.sh"
    script.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")

    calls: list[tuple[list[str], dict]] = []

    def fake_runner(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return _proc(argv, rc=0, stdout=b"doctor ok\n")

    # Explicit --script
    out = io.StringIO()
    code = commands.main(["ios-voice", "--script", str(script), "doctor", "--dry-run"], runner=fake_runner, out=out)
    assert code == 0 and "doctor ok" in out.getvalue()
    argv, kwargs = calls[-1]
    assert Path(argv[0]).name == "bash"
    assert argv[1:] == [str(script), "doctor"]
    assert kwargs["env"]["VOICE_DRY_RUN"] == "1"
    assert kwargs["cwd"] == tmp_path

    # Via MPWORKSPACE_IOS_VOICE_SCRIPT env var
    monkeypatch.setenv("MPWORKSPACE_IOS_VOICE_SCRIPT", str(script))
    out2 = io.StringIO()
    code2 = commands.main(["ios-voice", "status"], runner=fake_runner, out=out2)
    assert code2 == 0 and calls[-1][0][1:] == [str(script), "status"]

    # Missing script fails cleanly
    monkeypatch.setenv("MPWORKSPACE_IOS_VOICE_SCRIPT", str(tmp_path / "missing.sh"))
    out3 = io.StringIO()
    assert commands.main(["ios-voice", "status"], runner=fake_runner, out=out3) == 1
    assert "not found" in out3.getvalue()

    # Manifest exposes ios-voice and --profile "{profile}" on workspace & codeserver
    wm = manifest.wrapper_manifest()
    agents = {agent["label"]: agent for agent in wm["launch_agents"]}
    assert agents[manifest.WORKSPACE_DEFAULT_LABEL]["process_type"] == "Interactive"
    assert "process_type" not in agents[manifest.CODESERVER_DEFAULT_LABEL]
    assert wm["commands"]["workspace"]["argv"] == ["workspace-ctl", "workspace", "--profile", "{profile}"]
    assert wm["commands"]["codeserver"]["argv"] == [
        "workspace-ctl", "codeserver", "--profile", "{profile}", "--settings", "{codeserver_settings}",
    ]
    assert wm["commands"]["ios-voice"]["argv"] == ["workspace-ctl", "ios-voice"]
    assert any(c["name"] == "ios-voice" for c in wm["cli"]["commands"])
    assert wm["phases"][0]["argv"] == [
        "workspace-ctl", "codeserver", "install", "--profile", "{profile}", "--settings", "{codeserver_settings}",
    ]
    # Round-trip via --wrapper-manifest CLI
    out_m = io.StringIO()
    assert commands.main(["--wrapper-manifest"], out=out_m) == 0
    assert json.loads(out_m.getvalue()) == wm


def test_p0_02_slim_v2_profile_resolves_workspace_and_codeserver_services(tmp_path: Path, monkeypatch) -> None:
    """P0-02: Slimmed v2 workstation.yaml with plugin-owned services resolves workspace & codeserver cleanly."""
    from mpworkspace import codeserver as cs_mod

    fake_home = tmp_path / "home"
    profile_dir = tmp_path / "config" / "profiles"
    host_dir = tmp_path / "config" / "host"
    cs_dir = host_dir / "codeserver"
    src_root = tmp_path / "src"
    ws_plugin_dir = src_root / "packages" / "workspace"
    for d in (fake_home, profile_dir, cs_dir, ws_plugin_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(src_root))

    (host_dir / "host.yaml").write_text(
        yaml.safe_dump({
            "anchor": {
                "app_path": "{home}/Applications/Workspace Host.app",
                "executable_name": "workspace-host",
            },
            "codeserver_settings": "codeserver/codeserver.yaml",
        }),
        encoding="utf-8",
    )
    (cs_dir / "codeserver.yaml").write_text(
        "version: 4.100.0\nsha256: " + "a" * 64 + "\nbind_addr: 127.0.0.1:19191\n",
        encoding="utf-8",
    )
    real_plugin_yaml = Path(__file__).resolve().parents[1] / "mactrl-plugin.yaml"
    (ws_plugin_dir / "mactrl-plugin.yaml").write_text(real_plugin_yaml.read_text(encoding="utf-8"), encoding="utf-8")

    # Slimmed v2 profile: top-level services contain ONLY tailscaled, zero workspace/codeserver entries.
    slim_profile = profile_dir / "workstation.yaml"
    slim_profile.write_text(
        yaml.safe_dump({
            "state_dir": "{home}/Library/Application Support/mactrl",
            "cache_dir": "{home}/Library/Caches/mactrl",
            "machine": {"host_dir": "../host"},
            "enabled_modules": ["core", "documents", "workspace-cutover", "codeserver"],
            "plugins": [
                {
                    "name": "claude-workspace",
                    "source": "github:example/mactrl@main#packages/workspace",
                    "module": "documents",
                    "vars": {
                        "codeserver_settings": "{profile_dir}/../host/codeserver/codeserver.yaml",
                        "workspace_bundles": "{profile_dir}/../host/workspace-bundles.yaml",
                        "workspace_port": "18850",
                    },
                },
            ],
            "services": [
                {
                    "label": "org.macos-platform.tailscaled",
                    "domain": "system",
                    "program_arguments": ["/usr/bin/true"],
                    "plist_dir": "/Library/LaunchDaemons",
                },
            ],
            "service_retired_labels": {
                "org.macos-platform.workspace": ["com.local.workspace"],
                "org.macos-platform.codeserver": ["com.local.codeserver"],
            },
        }),
        encoding="utf-8",
    )

    loaded = commands._load_profile_lite(slim_profile)
    assert loaded is not None
    ws_spec = commands.workspace_service(loaded)
    assert ws_spec.label == "org.macos-platform.workspace"
    assert commands.service_flag(ws_spec, "port") == "18850"
    assert str(fake_home / "Applications/Workspace Host.app/Contents/MacOS/workspace-host") in ws_spec.program_arguments

    cs_spec = cs_mod._codeserver_service(loaded)
    assert cs_spec is not None and cs_spec.label == "org.macos-platform.codeserver"
    assert loaded.service_modules.get("org.macos-platform.codeserver") == "codeserver"
    assert loaded.service_retired_labels["org.macos-platform.codeserver"] == ["com.local.codeserver"]

    # Gated module off -> _codeserver_service(respect_gate=True) returns None, respect_gate=False returns spec.
    loaded.enabled_modules = ["core", "documents", "workspace-cutover"]
    assert cs_mod._codeserver_service(loaded, respect_gate=True) is None
    assert cs_mod._codeserver_service(loaded, respect_gate=False) is not None

    # `workspace-ctl workspace --profile <slim> status` runs without LookupError.
    out = io.StringIO()
    rc = commands.main(
        ["workspace", "--profile", str(slim_profile), "status"],
        runner=_FakeLaunchctl(),
        out=out,
        probe=lambda port: port in {18850, 18853},
    )
    assert rc == 0, out.getvalue()
    assert "org.macos-platform.workspace" in out.getvalue()


def test_p0_04_packaged_static_dir_order_and_wheel_contains_web_assets(tmp_path: Path) -> None:
    """P0-04: packaged_static_dir respects env/packaged/source/monorepo order and built wheel bundles web UI."""
    import subprocess
    import sys
    import zipfile

    fake_pkg = tmp_path / "site-packages" / "mpworkspace" / "__main__.py"
    fake_pkg.parent.mkdir(parents=True)
    fake_pkg.write_text("", encoding="utf-8")

    # 1. Packaged web/ next to __main__.py (non-editable wheel layout).
    pkg_web = fake_pkg.parent / "web"
    pkg_web.mkdir()
    (pkg_web / "index.html").write_text("<html>pkg</html>", encoding="utf-8")
    assert main_mod.packaged_static_dir(fake_pkg, env={}) == pkg_web

    # 2. MPWORKSPACE_STATIC_DIR overrides packaged web/.
    env_web = tmp_path / "env-web"
    env_web.mkdir()
    (env_web / "index.html").write_text("<html>env</html>", encoding="utf-8")
    assert main_mod.packaged_static_dir(fake_pkg, env={"MPWORKSPACE_STATIC_DIR": str(env_web)}) == env_web.resolve()

    # 3. Without packaged web/, falls back to MACTRL_SOURCE_DIR/packages/web.
    (pkg_web / "index.html").unlink()
    src_web = tmp_path / "src" / "packages" / "web"
    src_web.mkdir(parents=True)
    (src_web / "index.html").write_text("<html>src</html>", encoding="utf-8")
    assert main_mod.packaged_static_dir(fake_pkg, env={"MACTRL_SOURCE_DIR": str(tmp_path / "src")}) == src_web.resolve()

    # 4. Real wheel build bundles packages/web/ (excluding tests/) into mpworkspace/web/.
    import shutil

    ws_pkg_root = Path(__file__).resolve().parents[1]
    stage_pkgs = tmp_path / "stage_pkgs"
    stage_pkgs.mkdir()
    shutil.copytree(
        ws_pkg_root,
        stage_pkgs / "workspace",
        ignore=shutil.ignore_patterns("build", "*.egg-info", "__pycache__", ".pytest_cache", "tests"),
    )
    shutil.copytree(
        ws_pkg_root.parent / "web",
        stage_pkgs / "web",
        ignore=shutil.ignore_patterns("node_modules", "__pycache__", ".pytest_cache"),
    )
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    subprocess.check_call(
        [sys.executable, "-B", "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", str(stage_pkgs / "workspace"), "-w", str(wheel_dir)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    wheels = list(wheel_dir.glob("claude_workspace-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
    assert "mpworkspace/web/index.html" in names
    assert "mpworkspace/web/entries/main-entry.js" in names
    assert any(n.startswith("mpworkspace/web/vendor/") for n in names)
    assert not any(n.startswith("mpworkspace/web/tests/") for n in names)

