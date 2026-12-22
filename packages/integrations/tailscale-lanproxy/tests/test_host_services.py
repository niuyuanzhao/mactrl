"""Userspace tailscaled, inetd sshd, SSH client Include and Hammerspoon loader."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import stat

import pytest

from mpcore.launchd import ServiceSpec, render_plist_bytes, render_runbook
from mpcore.process import ProcessResult

from mpcli.installers import hammerspoon
from tailscale_lanproxy.network_daemons import (
    apply_ssh_include,
    render_ssh_include,
    sshd_check,
    sshd_install_steps,
    tailscaled_check,
    tailscaled_install_steps,
    tailscaled_login_step,
)

STATE = "/var/example/.tailscale-alt"


def _result(argv, stdout: bytes = b"", rc: int = 0) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0.0)


def _tailscaled() -> ServiceSpec:
    return ServiceSpec(
        label="org.example.tailscaled", domain="system", keep_alive=True,
        program_arguments=["/opt/homebrew/opt/tailscale/bin/tailscaled", f"--state={STATE}/state",
                           f"--socket={STATE}/sock", "--port=41642", "--tun=userspace-networking",
                           "--socks5-server=localhost:1055"],
        stdout_path="/tmp/tailscaled-alt.log", stderr_path="/tmp/tailscaled-alt.err",
    )


def _sshd() -> ServiceSpec:
    return ServiceSpec(
        label="org.example.sshd", domain="system", run_at_load=False, program="/usr/libexec/sshd-keygen-wrapper",
        program_arguments=["sshd-keygen-wrapper"], sockets={"Listeners": {"sock_service_name": "22222"}},
        inetd_compatibility={"wait": False, "instances": 42}, stderr_path="/tmp/sshd22222.err",
        posix_spawn_type="Interactive", materialize_dataless_files=True,
    )


def test_tailscaled_check_reports_socks_and_login_without_touching_live_ports() -> None:
    probed: list[int] = []

    def runner(argv):
        if argv[0] == "/bin/launchctl":
            return _result(argv)
        return _result(argv, rc=1)

    state = tailscaled_check(_tailscaled(), runner=runner, probe=lambda port: probed.append(port) or True)
    assert probed == [1055]
    assert state.loaded and state.listening and state.logged_in is False
    assert f"--socket={STATE}/sock up" in state.notes[0]


def test_tailscaled_install_kills_strays_after_bootout_and_checks_binary(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[0] == "/usr/bin/pgrep":
            return _result(argv, b"700\n812\n")
        return _result(argv, b"state = running\npid = 700\n")

    with pytest.raises(FileNotFoundError, match="tailscaled executable not found"):
        tailscaled_install_steps(_tailscaled(), staging_dir=tmp_path, runner=runner, binary_exists=lambda _: False)

    steps = tailscaled_install_steps(_tailscaled(), staging_dir=tmp_path, runner=runner, binary_exists=lambda _: True)
    argvs = [s.argv for s in steps]
    bootout_idx = next(i for i, a in enumerate(argvs) if a[:3] == ("/usr/bin/sudo", "/bin/launchctl", "bootout"))
    kill_idx = next(i for i, a in enumerate(argvs) if a == ("/usr/bin/sudo", "/bin/kill", "812"))
    boot_idx = len(argvs) - 1
    assert bootout_idx < kill_idx < boot_idx, "stray PIDs are killed after bootout and before bootstrap"
    assert not any(a[1:3] == ("/bin/kill", "700") for a in argvs), "the launchd-owned instance is left alone"
    # POSIX ERE: dots escaped, `-` and `/` left unescaped.
    assert calls[0] == ["/usr/bin/pgrep", "-f", f"--state={STATE}/state".replace(".", "\\.")]
    assert "\\-" not in calls[0][2] and "\\/" not in calls[0][2]
    assert "pkill" not in render_runbook(steps) and "killall" not in render_runbook(steps)
    assert tailscaled_login_step(_tailscaled()).argv == ("/usr/bin/sudo", "/opt/homebrew/bin/tailscale",
                                                         f"--socket={STATE}/sock", "up")


def test_sshd_is_a_socket_activated_daemon_matching_the_legacy_plist(tmp_path: Path) -> None:
    spec = _sshd()
    parsed = plistlib.loads(render_plist_bytes(spec))
    assert parsed["Sockets"] == {"Listeners": {"SockServiceName": "22222"}}
    assert parsed["inetdCompatibility"] == {"Wait": False, "Instances": 42}
    assert parsed["MaterializeDatalessFiles"] is True and parsed["Program"] == "/usr/libexec/sshd-keygen-wrapper"
    state = sshd_check(spec, runner=lambda argv: _result(argv, rc=3), probe=lambda port: port == 22222)
    assert (state.loaded, state.listening) == (False, True)
    steps = sshd_install_steps(spec, staging_dir=tmp_path)
    assert steps[-1].argv[-1] == "/Library/LaunchDaemons/org.example.sshd.plist"
    assert (tmp_path / "org.example.sshd.plist").read_bytes() == render_plist_bytes(spec)


@pytest.mark.skipif("MP_PARITY_LEGACY_ROOT" not in os.environ, reason="legacy parity probe")
def test_sshd_spec_renders_the_legacy_daemon_keys() -> None:
    legacy = plistlib.loads((Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "ssh" / "com.local.sshd22222.plist").read_bytes())
    ours = plistlib.loads(render_plist_bytes(_sshd()))
    for key in ("Program", "ProgramArguments", "Sockets", "inetdCompatibility", "POSIXSpawnType",
                "MaterializeDatalessFiles"):
        assert ours[key] == legacy[key], key


LEGACY_BLOCK = "# >>> Legacy ssh_config.d >>>\nInclude /old/repo/ssh/ssh_config.d/*.conf\n# <<< Legacy ssh_config.d <<<\n\n"


def test_ssh_include_replaces_retired_blocks_and_stays_first(tmp_path: Path) -> None:
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text(LEGACY_BLOCK + "Host example\n    HostName example.invalid\n")
    glob = str(tmp_path / "private dir" / "ssh_config.d" / "*.conf")
    assert apply_ssh_include(config, glob, retired_markers=["Legacy ssh_config.d"], dry_run=True) is True
    assert config.read_text().startswith(LEGACY_BLOCK), "dry run never writes"
    assert apply_ssh_include(config, glob, retired_markers=["Legacy ssh_config.d"]) is True
    text = config.read_text()
    assert text.startswith(f'# >>> macos-platform ssh_config.d >>>\nInclude "{glob}"\n')
    assert "/old/repo" not in text and text.count("Include") == 1 and text.endswith("HostName example.invalid\n")
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert apply_ssh_include(config, glob, retired_markers=["Legacy ssh_config.d"]) is False
    with pytest.raises(ValueError, match="unterminated"):
        render_ssh_include("# >>> macos-platform ssh_config.d >>>\nInclude x\n", glob)


def test_hammerspoon_loader_points_at_packaged_hotkeys(tmp_path: Path) -> None:
    lua = hammerspoon.PACKAGED_INIT.read_text()
    assert '{"ctrl", "cmd"}, "T"' in lua and '{"cmd", "alt", "ctrl"}, "T"' in lua
    assert '"-u", "TMUX", "-u", "TMUX_PANE"' in lua and "hs.execute" not in lua
    odd = tmp_path / 'dir "q" \\ x' / "init.lua"
    stub = hammerspoon.render_loader(odd)
    assert 'local platform_init = "' + str(odd).replace("\\", "\\\\").replace('"', '\\"') + '"' in stub
    assert hammerspoon.install_loader(tmp_path, dry_run=True) is True
    assert not hammerspoon.loader_path(tmp_path).exists()
    assert hammerspoon.install_loader(tmp_path) is True
    assert hammerspoon.install_loader(tmp_path) is False
    state = hammerspoon.check(tmp_path, app_path=tmp_path / "missing.app")
    assert state.loader_current and not state.app_installed


def _network_host(tmp_path: Path, **extra):
    from mphost.settings import AnchorAppSettings, HostSettings, ServiceLabels

    return HostSettings(
        anchor=AnchorAppSettings(app_path="/Applications/Example Host.app", executable_name="example-host"),
        labels=ServiceLabels(tailscaled="org.example.tailscaled", lanproxy="org.example.lanproxy"),
        staging_dir=str(tmp_path / "staging"),
        **extra,
    )


def _network_profile(tmp_path: Path, host, *specs: ServiceSpec):
    from types import SimpleNamespace

    return SimpleNamespace(
        services=list(specs), host=host, state_dir=str(tmp_path / "state"),
        machine=None, enabled_modules=[], service_modules={},
    )


class _FakeLaunchctl:
    def __init__(self, domain: str) -> None:
        self.domain = domain
        self.jobs: dict[str, int | None] = {}
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        cmd = list(argv)
        self.calls.append(cmd)
        sub = cmd[1]
        if sub == "print":
            if cmd[2] not in self.jobs:
                return _result(cmd, rc=3)
            pid = self.jobs[cmd[2]]
            return _result(cmd, f"state = running\npid = {pid}\n".encode() if pid else b"state = waiting\n")
        if sub == "bootstrap":
            plist = plistlib.loads(Path(cmd[3]).read_bytes())
            self.jobs[f"{cmd[2]}/{plist['Label']}"] = 4242
            return _result(cmd)
        if sub == "bootout":
            self.jobs.pop(cmd[2], None)
            return _result(cmd)
        if sub in ("kill", "kickstart"):
            self.jobs[cmd[-1]] = 4242
            return _result(cmd)
        raise AssertionError(cmd)


def test_tailscale_macctl_command_writes_include_and_prints_steps_until_current(tmp_path: Path) -> None:
    from tailscale_lanproxy.network_daemons import network_macctl_command
    from mphost.settings import SshClientSettings

    fake_bin = tmp_path / "tailscaled"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)
    config = tmp_path / ".ssh" / "config"
    host = _network_host(tmp_path, ssh=SshClientSettings(config=str(config), include_glob=str(tmp_path / "d" / "*.conf")))
    spec = ServiceSpec(
        label="org.example.tailscaled", domain="system", keep_alive=True, plist_dir=str(tmp_path / "daemons"),
        program_arguments=[str(fake_bin), "--state=/var/example/ts/state", "--socket=/var/example/ts/sock",
                           "--socks5-server=localhost:1055"],
    )
    lines: list[str] = []
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        return _result(argv, rc=0 if argv[0] == "/bin/launchctl" else 1)

    rc = network_macctl_command(_network_profile(tmp_path, host, spec), "tailscale", [], runner=runner,
                                probe=lambda port: True, out=lines.append)
    text = "\n".join(lines)
    assert rc == 1 and "/usr/bin/sudo /bin/launchctl bootstrap system" in text
    assert "--socket=/var/example/ts/sock up" in text
    assert config.read_text().startswith("# >>> macos-platform ssh_config.d >>>")
    assert not any(call[0] == "/usr/bin/sudo" for call in calls), "root commands are printed, never run"
    (tmp_path / "daemons").mkdir()
    (tmp_path / "daemons" / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec).replace(b"\t", b"  ") + b"\n")
    lines.clear()
    assert network_macctl_command(_network_profile(tmp_path, host, spec), "tailscale", [], runner=runner,
                                  probe=lambda port: True, out=lines.append) == 0
    assert any("is current" in line for line in lines)


def test_lanproxy_macctl_command_installs_verifies_and_uninstalls(tmp_path: Path) -> None:
    from tailscale_lanproxy.network_daemons import network_macctl_command

    fake = _FakeLaunchctl(f"gui/{os.getuid()}")
    anchor = "/Applications/Example Host.app/Contents/MacOS/example-host"
    spec = ServiceSpec(
        label="org.example.lanproxy", keep_alive=True, plist_dir=str(tmp_path / "agents"),
        program_arguments=[anchor, "--", "/usr/bin/python3", "-m", "tailscale_lanproxy.socks_forward",
                           "--port=8899", "--socks-port=1055"],
    )
    profile = _network_profile(tmp_path, _network_host(tmp_path), spec)
    lines: list[str] = []
    assert network_macctl_command(profile, "lanproxy", [], runner=fake,
                                  probe=lambda port: port == 8899, out=lines.append, sleep=lambda s: None) == 0
    assert any("SOCKS5 port 1055 is not listening" in line for line in lines)
    assert (tmp_path / "agents" / "org.example.lanproxy.plist").read_bytes() == render_plist_bytes(spec)
    assert any(call[1] == "bootstrap" for call in fake.calls)
    assert network_macctl_command(profile, "lanproxy", [], runner=fake,
                                  probe=lambda port: True, out=lines.append, sleep=lambda s: None) == 0
    assert "is current and running (127.0.0.1:8899)" in lines[-1]
    lines.clear()
    assert network_macctl_command(profile, "lanproxy", [], runner=fake,
                                  probe=lambda port: port == 1055, out=lines.append, sleep=lambda s: None) == 1
    assert any("port 8899 is not listening" in line for line in lines)
    assert network_macctl_command(profile, "lanproxy", ["uninstall"], runner=fake, out=lines.append) == 0
    assert not (tmp_path / "agents" / "org.example.lanproxy.plist").exists()


def test_network_macctl_command_usage_and_errors(tmp_path: Path) -> None:
    from tailscale_lanproxy.network_daemons import network_macctl_command

    profile = _network_profile(tmp_path, _network_host(tmp_path))
    lines: list[str] = []
    assert network_macctl_command(profile, "tailscale", ["--extra"], out=lines.append) == 2
    assert network_macctl_command(profile, "lanproxy", ["purge"], out=lines.append) == 2
    assert network_macctl_command(profile, "unknown", [], out=lines.append) == 2
    assert network_macctl_command(profile, "lanproxy", [], out=lines.append) == 1


def test_network_daemons_standalone_cli_and_wrapper_manifest(tmp_path: Path) -> None:
    import json
    import yaml
    from tailscale_lanproxy import network_daemons

    lines: list[str] = []
    assert network_daemons.main(["--wrapper-manifest"], out=lines.append) == 0
    manifest = json.loads("\n".join(lines))
    assert manifest == network_daemons.wrapper_manifest()
    assert manifest["schema_version"] == 1
    assert manifest["name"] == "network-daemons"

    ssh_cfg = tmp_path / ".ssh" / "config"
    cfg_file = tmp_path / "network.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "host": {
                "staging_dir": str(tmp_path / "staging"),
                "labels": {
                    "tailscaled": "org.example.tailscaled",
                    "lanproxy": "org.example.lanproxy",
                    "sshd": "org.example.sshd",
                },
                "ssh": {
                    "config": str(ssh_cfg),
                    "include_glob": str(tmp_path / "ssh_config.d" / "*.conf"),
                },
            },
            "services": [
                _sshd().model_copy(update={"plist_dir": str(tmp_path / "daemons")}).model_dump(),
            ],
        }),
        encoding="utf-8",
    )
    lines.clear()
    rc = network_daemons.main(
        ["--config", str(cfg_file), "ssh", "--dry-run"],
        runner=lambda argv: _result(argv, rc=3),
        probe=lambda port: False,
        out=lines.append,
    )
    assert rc == 0
    assert any("would write" in line for line in lines)
    assert any("would stage root install steps" in line for line in lines)
    assert not ssh_cfg.exists()

    lines.clear()
    rc = network_daemons.main(
        ["--config", str(cfg_file), "ssh"],
        runner=lambda argv: _result(argv, rc=3),
        probe=lambda port: False,
        out=lines.append,
    )
    assert rc == 1
    assert ssh_cfg.is_file() and "Include " in ssh_cfg.read_text()
    assert any("/usr/bin/sudo /bin/launchctl bootstrap system" in line for line in lines)


@pytest.mark.parametrize("suffix", ["toml", "json", "yaml"])
@pytest.mark.parametrize("host_source", ["top-level", "packages_dir", "shell_dir", "environment"])
def test_standalone_profile_host_sources_and_service_templates(tmp_path, monkeypatch, suffix, host_source):
    from tailscale_lanproxy import network_daemons

    home = tmp_path / "home"
    host_dir = tmp_path / "host"
    profile_dir = tmp_path / "profiles"
    host_dir.mkdir()
    profile_dir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_BREW_PREFIX", str(tmp_path / "brew"))
    monkeypatch.delenv("MACTRL_HOST_DIR", raising=False)
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    doc = {
        "state_dir": "{home}/state",
        "services": [{"label": "org.example.daemon", "domain": "system", "module": "network",
                      "program_arguments": ["{brew_prefix}/bin/demo"]}],
    }
    if host_source == "top-level":
        doc["ssh"] = {"include_glob": "{home}/ssh/includes/*.conf"}
        expected = home / "ssh/includes/*.conf"
    else:
        expected = host_dir / "includes/*.conf"
        (host_dir / "host.yaml").write_text('ssh: {include_glob: "{host_dir}/includes/*.conf"}\n')
        if host_source == "environment":
            doc["machine"] = {"host_dir": "wrong"}
            monkeypatch.setenv("MACTRL_HOST_DIR", str(host_dir))
        else:
            doc["machine"] = {host_source: f"../{host_source}"}
        doc["services"][0]["program_arguments"].append("{host_dir}/aliases.json")
    profile = profile_dir / f"profile.{suffix}"
    if suffix == "toml":
        machine = doc.get("machine") or {}
        arguments = json.dumps(doc["services"][0]["program_arguments"])
        settings = [f'{k} = "{v}"' for k, v in machine.items()]
        if "ssh" in doc:
            settings = ['[ssh]', 'include_glob = "{home}/ssh/includes/*.conf"']
        elif settings:
            settings.insert(0, "[machine]")
        profile.write_text("\n".join(['state_dir = "{home}/state"', *settings, "[[services]]",
                                      'label = "org.example.daemon"', 'domain = "system"', 'module = "network"',
                                      f"program_arguments = {arguments}"]))
    else:
        profile.write_text(json.dumps(doc))  # JSON is also valid YAML.
    loaded = network_daemons._load_standalone_profile(profile)
    assert loaded.host["ssh"]["include_glob"] == str(expected)
    assert loaded.state_dir == str(home / "state")
    args = [str(tmp_path / "brew/bin/demo")]
    if host_source != "top-level":
        args.append(str(host_dir / "aliases.json"))
    assert loaded.services[0].program_arguments == args


@pytest.mark.parametrize("services", [{"not": "a list"}, [{"label": "malformed", "program_arguments": []}]])
def test_standalone_profile_rejects_malformed_service_declarations(tmp_path, services):
    from tailscale_lanproxy import network_daemons

    if isinstance(services, list):
        services = [{"label": "org.example.valid", "program_arguments": ["/usr/bin/true"]}, *services]
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"services": services}))
    out = []
    assert network_daemons.main(["--config", str(profile), "ssh", "--check", "--json"], out=out.append,
                                runner=lambda _: pytest.fail("invalid profile must not run probes")) == 1
    assert json.loads(out[0])["status"] == "failed"


def test_network_daemons_d24_p26_s56_and_d36_cutover_safety(tmp_path: Path, monkeypatch) -> None:
    """D-24 no brew_restart_service for tailscale; P-26 MACTRL_HOST_DIR; S-56 safe kill; D-36 lanproxy deferral."""
    from tailscale_lanproxy import network_daemons

    # D-24: tailscale must NOT be in brew_restart_service.
    req = network_daemons.wrapper_manifest()["requires"]
    assert "tailscale" not in (req.get("brew_restart_service") or [])

    # P-26: MACTRL_HOST_DIR takes precedence over MACOS_PLATFORM_HOST_DIR.
    monkeypatch.setenv("MACTRL_HOST_DIR", str(tmp_path / "mactrl-host"))
    monkeypatch.setenv("MACOS_PLATFORM_HOST_DIR", str(tmp_path / "legacy-host"))
    assert network_daemons._host_dir_from_profile(object()) == tmp_path / "mactrl-host"
    monkeypatch.delenv("MACTRL_HOST_DIR")
    assert network_daemons._host_dir_from_profile(object()) == tmp_path / "legacy-host"

    # S-56: tailscale cutover runbook excludes retired daemon PID and marks stray kill allow_failure=True.
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    (daemons / "com.local.tailscaled-secondary.plist").write_text("<plist/>", encoding="utf-8")
    fake_bin = tmp_path / "tailscaled"
    fake_bin.write_text("#!/bin/sh\nexit 0\n")
    fake_bin.chmod(0o755)
    spec = ServiceSpec(
        label="org.example.tailscaled",
        domain="system",
        keep_alive=True,
        plist_dir=str(daemons),
        program_arguments=[
            str(fake_bin),
            f"--state={STATE}/state",
            f"--socket={STATE}/sock",
            "--socks5-server=localhost:1055",
        ],
    )
    profile = _network_profile(tmp_path, _network_host(tmp_path), spec)
    profile.service_retired_labels = {spec.label: ["com.local.tailscaled-secondary"]}

    def runner(argv):
        if argv[0] == "/usr/bin/pgrep":
            # 701 is owned by retired com.local.tailscaled-secondary; 999 is an actual stray.
            return _result(argv, b"701\n999\n")
        if argv[0] == "/bin/launchctl" and argv[2].endswith("com.local.tailscaled-secondary"):
            return _result(argv, b"state = running\npid = 701\n")
        return _result(argv, rc=3)

    steps = network_daemons.tailscaled_install_steps(
        spec,
        staging_dir=tmp_path / "staging",
        runner=runner,
        binary_exists=lambda _: True,
        retired_labels=["com.local.tailscaled-secondary"],
    )
    kill_steps = [s for s in steps if s.argv[:2] == ("/usr/bin/sudo", "/bin/kill")]
    assert [s.argv[2] for s in kill_steps] == ["999"]
    assert all(s.allow_failure is True for s in kill_steps)

    retire_steps = network_daemons._retired_system_uninstall_steps(profile, spec)
    assert any(s.repeat_until_failure and "com.local.tailscaled-secondary" in s.argv[-1] for s in retire_steps)

    # D-36: lanproxy refuses to bootstrap replacement when retired legacy anchored job is deferred.
    agents = tmp_path / "agents"
    agents.mkdir()
    anchor = "/Applications/Example Host.app/Contents/MacOS/example-host"
    lp_spec = ServiceSpec(
        label="org.example.lanproxy",
        keep_alive=True,
        plist_dir=str(agents),
        program_arguments=[anchor, "--", "/usr/bin/python3", "-m", "tailscale_lanproxy.socks_forward", "--port=8899"],
    )
    legacy_lp = ServiceSpec(
        label="com.local.socks-webforward",
        keep_alive=True,
        plist_dir=str(agents),
        program_arguments=[anchor, "--", "/usr/bin/python3", "/legacy/socks.py"],
    )
    (agents / "com.local.socks-webforward.plist").write_bytes(render_plist_bytes(legacy_lp))
    from mpcore import launchd as core_launchd
    lp_profile = _network_profile(tmp_path, _network_host(tmp_path), lp_spec)
    lp_profile.service_retired_labels = {"org.example.lanproxy": ["com.local.socks-webforward"]}
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 777 if pid == 888 else 1)

    lp_calls: list[list[str]] = []

    def lp_runner(argv):
        lp_calls.append(list(argv))
        if argv[0] == "/bin/ps":
            return _result(argv, b" 777 1 example-host\n 888 1 escaped-child\n")
        if argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/com.local.socks-webforward"):
            return _result(argv, b"state = running\npid = 777\n")
        return _result(argv, rc=3)

    out_lines: list[str] = []
    rc_lp = network_daemons.lanproxy_command(lp_profile, [], runner=lp_runner, out=out_lines.append, sleep=lambda _: None)
    assert rc_lp == 1
    assert any("com.local.socks-webforward" in line for line in out_lines)
    assert not any(c[:2] == ["/bin/launchctl", "bootstrap"] for c in lp_calls)
    assert not (agents / "org.example.lanproxy.plist").exists()


def test_network_daemons_workstation_profile_host_dir_templates_manifest_and_json(tmp_path: Path, monkeypatch) -> None:
    import json
    import yaml
    from tailscale_lanproxy import network_daemons

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)

    # Verify manifest phases all have real argv and default staging_dir uses mactrl
    manifest = network_daemons.wrapper_manifest()
    phases = {p["name"]: p for p in manifest["phases"]}
    assert phases["tailscale"]["argv"] == ["tailscale-lanproxy", "--config", "{profile}", "tailscale", "--check"]
    assert phases["lanproxy"]["argv"] == ["tailscale-lanproxy", "--config", "{profile}", "lanproxy"]
    assert phases["ssh"]["argv"] == ["tailscale-lanproxy", "--config", "{profile}", "ssh", "--client-only"]
    assert phases["ssh"]["kind"] == "step"
    assert phases["ssh-sshd"]["argv"] == ["tailscale-lanproxy", "--config", "{profile}", "ssh", "--check"]
    assert phases["ssh-sshd"]["kind"] == "probe"
    assert network_daemons._DEFAULT_STAGING_DIR == "~/Library/Application Support/mactrl/launchd-daemons"

    # Workstation-style profile with machine.host_dir: ../host and templates across services + host.yaml
    profiles_dir = tmp_path / "profiles"
    host_dir = tmp_path / "host"
    profiles_dir.mkdir()
    host_dir.mkdir()
    (host_dir / "host.yaml").write_text(
        yaml.safe_dump({
            "anchor": {"app_path": "{home}/Applications/Host.app", "executable_name": "host-anchor"},
            "ssh": {"config": "{home}/.ssh/config", "include_glob": "{host_dir}/ssh_config.d/*.conf"},
            "staging_dir": "{state_dir}/launchd-daemons",
        }),
        encoding="utf-8",
    )
    profile_file = profiles_dir / "workstation.yaml"
    profile_file.write_text(
        yaml.safe_dump({
            "state_dir": "{home}/state",
            "cache_dir": "{home}/cache",
            "machine": {"host_dir": "../host"},
            "enabled_modules": ["integrations"],
            "services": [
                {
                    "label": "org.macos-platform.tailscaled",
                    "domain": "system",
                    "keep_alive": True,
                    "program_arguments": [
                        "{brew_prefix}/opt/tailscale/bin/tailscaled",
                        "--state={state_dir}/ts/state",
                        "--socket={state_dir}/ts/sock",
                        "--socks5-server=localhost:1055",
                    ],
                },
                {
                    "label": "org.macos-platform.lanproxy",
                    "keep_alive": True,
                    "program_arguments": [
                        "{local_bin}/python3",
                        "-m",
                        "tailscale_lanproxy.socks_forward",
                        "--port=8899",
                        "--socks-port=1055",
                    ],
                },
            ],
            "service_modules": {
                "org.macos-platform.tailscaled": "tailscaled",
                "org.macos-platform.lanproxy": "lanproxy",
            },
        }),
        encoding="utf-8",
    )

    loaded = network_daemons._load_standalone_profile(profile_file)
    assert loaded.host["ssh"]["config"] == f"{fake_home}/.ssh/config"
    assert loaded.host["ssh"]["include_glob"] == f"{host_dir.resolve()}/ssh_config.d/*.conf"
    assert loaded.host["staging_dir"] == f"{fake_home}/state/launchd-daemons"
    assert loaded.services[0].program_arguments[1] == f"--state={fake_home}/state/ts/state"
    assert loaded.services[1].program_arguments[0] == f"{fake_home}/.local/bin/python3"

    # Disabled services skip cleanly with exit 0 and valid JSON
    for cmd, extra in (("tailscale", ["--check", "--json"]), ("lanproxy", ["--json"]), ("ssh", ["--dry-run", "--json"])):
        lines: list[str] = []
        rc = network_daemons.main(
            ["--config", str(profile_file), cmd, *extra],
            runner=lambda argv: _result(argv, rc=3),
            probe=lambda port: False,
            out=lines.append,
        )
        assert rc == 0, (cmd, lines)
        payload = json.loads("\n".join(lines))
        assert payload["exit_code"] == 0
        if cmd in ("tailscale", "lanproxy"):
            assert payload["status"] == "skipped"
        else:
            assert payload["status"] == "ok"
            assert not (fake_home / ".ssh" / "config").exists()

    # Live ssh --json writes ~/.ssh/config Include cleanly
    lines = []
    rc = network_daemons.main(["--config", str(profile_file), "ssh", "--json"], out=lines.append)
    assert rc == 0
    payload = json.loads("\n".join(lines))
    assert payload["status"] == "changed"
    assert f"Include {host_dir.resolve()}/ssh_config.d/*.conf" in (fake_home / ".ssh" / "config").read_text()


def test_ssh_check_is_strictly_read_only_and_slim_v2_profile_merges_lanproxy(
    tmp_path: Path, monkeypatch,
) -> None:
    """S-57 & P0-02: `ssh --check` performs 0 writes; `_load_standalone_profile` merges v2 plugin services."""
    import json
    import yaml
    from mpcore.launchd import SocketListener
    from tailscale_lanproxy import network_daemons

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # S-57: ssh --check must NOT create ~/.ssh/config or stage sshd.plist.
    ssh_cfg = fake_home / ".ssh" / "config"
    staging_dir = tmp_path / "staging"
    sshd_spec = ServiceSpec(
        label="org.macos-platform.sshd",
        domain="system",
        program_arguments=["/usr/sbin/sshd", "-i"],
        plist_dir=str(tmp_path / "daemons"),
        sockets={"Listeners": SocketListener(sock_service_name="2222")},
    )
    host_cfg = {
        "anchor": {"app_path": str(fake_home / "Applications" / "Host.app"), "executable_name": "host-anchor"},
        "ssh": {"config": str(ssh_cfg), "include_glob": str(tmp_path / "ssh_config.d" / "*.conf")},
        "staging_dir": str(staging_dir),
    }
    profile = _network_profile(tmp_path, host_cfg, sshd_spec)
    out_lines: list[str] = []
    rc = network_daemons.ssh_command(
        profile,
        ["--check", "--json"],
        runner=lambda argv: _result(argv, rc=3),
        probe=lambda port: False,
        out=out_lines.append,
    )
    assert rc == 1
    payload = json.loads("\n".join(out_lines))
    assert payload["status"] == "failed"
    assert not ssh_cfg.exists()
    assert not staging_dir.exists()

    # P0-02: slimmed v2 profile declaring tailscale-lanproxy in `plugins:` (NOT `services:`) resolves lanproxy.
    pkg_dir = Path(__file__).resolve().parents[1]
    assert (pkg_dir / "mactrl-plugin.yaml").is_file()
    profiles_dir = tmp_path / "v2" / "profiles"
    host_dir = tmp_path / "v2" / "host"
    profiles_dir.mkdir(parents=True)
    host_dir.mkdir(parents=True)
    (host_dir / "host.yaml").write_text(
        yaml.safe_dump({
            "anchor": {"app_path": "{home}/Applications/Host.app", "executable_name": "host-anchor"},
            "staging_dir": "{state_dir}/launchd-daemons",
        }),
        encoding="utf-8",
    )
    v2_profile = profiles_dir / "workstation.yaml"
    v2_profile.write_text(
        yaml.safe_dump({
            "state_dir": "{home}/state",
            "cache_dir": "{home}/cache",
            "machine": {"host_dir": "../host"},
            "enabled_modules": ["lanproxy"],
            "plugins": [{"source": f"path:{pkg_dir}"}],
            "services": [],
        }),
        encoding="utf-8",
    )
    loaded = network_daemons._load_standalone_profile(v2_profile)
    labels = [svc.label for svc in loaded.services]
    assert "org.macos-platform.lanproxy" in labels
    assert loaded.service_modules["org.macos-platform.lanproxy"] == "lanproxy"


def test_lanproxy_and_system_daemons_retire_legacy_labels_before_bootstrap_and_probe(tmp_path: Path) -> None:
    import yaml
    from tailscale_lanproxy import network_daemons

    agents = tmp_path / "agents"
    daemons = tmp_path / "daemons"
    agents.mkdir()
    daemons.mkdir()

    legacy_lanproxy = "com.local.socks-webforward"
    legacy_lanproxy_plist = agents / f"{legacy_lanproxy}.plist"
    legacy_lanproxy_plist.write_bytes(plistlib.dumps({
        "Label": legacy_lanproxy,
        "ProgramArguments": ["/usr/bin/true"],
        "KeepAlive": True,
    }))
    legacy_ts_plist = daemons / "com.local.tailscaled-alt.plist"
    legacy_ts_plist.write_bytes(b"legacy")
    legacy_sshd_plist = daemons / "com.local.sshd22222.plist"
    legacy_sshd_plist.write_bytes(b"legacy")

    fake_ts_bin = tmp_path / "tailscaled"
    fake_ts_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_ts_bin.chmod(0o755)

    cfg_file = tmp_path / "profile.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "host": {
                "staging_dir": str(tmp_path / "staging"),
                "labels": {
                    "tailscaled": "org.macos-platform.tailscaled",
                    "lanproxy": "org.macos-platform.lanproxy",
                    "sshd": "org.macos-platform.sshd",
                },
            },
            "service_retired_labels": {
                "org.macos-platform.lanproxy": [legacy_lanproxy],
                "org.macos-platform.tailscaled": ["com.local.tailscaled-alt"],
                "org.macos-platform.sshd": ["com.local.sshd22222"],
            },
            "services": [
                {
                    "label": "org.macos-platform.lanproxy",
                    "keep_alive": True,
                    "plist_dir": str(agents),
                    "program_arguments": ["/usr/bin/python3", "-m", "tailscale_lanproxy.socks_forward", "--port=8899", "--socks-port=1055"],
                },
                {
                    "label": "org.macos-platform.tailscaled",
                    "domain": "system",
                    "keep_alive": True,
                    "plist_dir": str(daemons),
                    "program_arguments": [
                        str(fake_ts_bin),
                        "--state=/var/example/ts/state",
                        "--socket=/var/example/ts/sock",
                        "--socks5-server=localhost:1055",
                    ],
                },
                _sshd().model_copy(update={"label": "org.macos-platform.sshd", "plist_dir": str(daemons)}).model_dump(),
            ],
        }),
        encoding="utf-8",
    )

    events: list[tuple[str, str]] = []
    fake = _FakeLaunchctl(f"gui/{os.getuid()}")
    fake.jobs[f"gui/{os.getuid()}/{legacy_lanproxy}"] = 9999

    def tracking_runner(argv):
        cmd = list(argv)
        if cmd[0].endswith("launchctl") and cmd[1] == "bootout":
            events.append(("bootout", cmd[2]))
        elif cmd[0].endswith("launchctl") and cmd[1] == "bootstrap":
            events.append(("bootstrap", Path(cmd[3]).stem))
        return fake(cmd)

    def tracking_probe(port: int) -> bool:
        events.append(("probe", str(port)))
        return port == 8899

    lines: list[str] = []
    rc = network_daemons.main(
        ["--config", str(cfg_file), "lanproxy"],
        runner=tracking_runner,
        probe=tracking_probe,
        out=lines.append,
        sleep=lambda _: None,
    )
    assert rc == 0, lines
    assert not legacy_lanproxy_plist.exists()
    assert (agents / "org.macos-platform.lanproxy.plist").is_file()
    bootout_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootout" and tgt.endswith(legacy_lanproxy))
    boot_idx = next(i for i, (op, tgt) in enumerate(events) if op == "bootstrap" and tgt == "org.macos-platform.lanproxy")
    probe_idx = next(i for i, (op, tgt) in enumerate(events) if op == "probe" and tgt == "8899")
    assert bootout_idx < boot_idx < probe_idx

    # tailscale and ssh runbooks prepend privileged_uninstall_steps for existing retired LaunchDaemons
    ts_lines: list[str] = []
    rc_ts = network_daemons.main(
        ["--config", str(cfg_file), "tailscale"],
        runner=lambda argv: _result(argv, rc=3),
        probe=lambda _: False,
        out=ts_lines.append,
    )
    ts_text = "\n".join(ts_lines)
    assert rc_ts == 1
    assert "bootout system/com.local.tailscaled-alt" in ts_text
    assert ts_text.index("bootout system/com.local.tailscaled-alt") < ts_text.index("bootstrap system")

    ssh_lines: list[str] = []
    rc_ssh = network_daemons.main(
        ["--config", str(cfg_file), "ssh"],
        runner=lambda argv: _result(argv, rc=3),
        probe=lambda _: False,
        out=ssh_lines.append,
    )
    ssh_text = "\n".join(ssh_lines)
    assert rc_ssh == 1
    assert "bootout system/com.local.sshd22222" in ssh_text
    assert ssh_text.index("bootout system/com.local.sshd22222") < ssh_text.index("bootstrap system")


def test_lanproxy_dependents_probe_fails_closed_when_ps_fails(tmp_path: Path) -> None:
    """Row #14: a failed `ps` observation must fail closed and defer anchor reload."""
    from tailscale_lanproxy import network_daemons

    agents = tmp_path / "agents"
    agents.mkdir()
    anchor = "/Applications/Example Host.app/Contents/MacOS/example-host"
    old_spec = ServiceSpec(
        label="org.example.lanproxy",
        keep_alive=True,
        plist_dir=str(agents),
        program_arguments=[anchor, "--", "/usr/bin/python3", "-m", "tailscale_lanproxy.socks_forward", "--port=8898"],
    )
    new_spec = old_spec.model_copy(
        update={
            "program_arguments": [anchor, "--", "/usr/bin/python3", "-m", "tailscale_lanproxy.socks_forward", "--port=8899"],
        }
    )
    (agents / "org.example.lanproxy.plist").write_bytes(render_plist_bytes(old_spec))
    profile = _network_profile(tmp_path, _network_host(tmp_path), new_spec)

    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[0] == "/bin/ps":
            return _result(argv, rc=1)
        if argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/org.example.lanproxy"):
            return _result(argv, b"state = running\npid = 777\n")
        return _result(argv, rc=3)

    out_lines: list[str] = []
    rc = network_daemons.lanproxy_command(profile, [], runner=runner, out=out_lines.append, sleep=lambda _: None)
    assert rc == 1
    assert any("not reloaded while processes outside its anchor depend on it" in line for line in out_lines)
    assert not any(c[:2] == ["/bin/launchctl", "bootout"] for c in calls)
    assert not any(c[:2] == ["/bin/launchctl", "bootstrap"] for c in calls)
