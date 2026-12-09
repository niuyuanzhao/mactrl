"""SSH network-daemon command integration tests (temp HOME, fake tools)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mpcli.manifest import PlatformProfile, load_profile
from mpcore.launchd import ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult
from tailscale_lanproxy import network_daemons


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("MACTRL_HOST_DIR", raising=False)
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    return home_dir


def _profile(tmp_path: Path, **fields) -> PlatformProfile:
    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    return PlatformProfile(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        machine={"host_dir": str(host_dir)},
        **fields,
    )


def _sshd_service(daemons: Path) -> dict:
    return {
        "label": "org.macos-platform.sshd",
        "domain": "system",
        "program": "/usr/libexec/sshd-keygen-wrapper",
        "program_arguments": ["sshd-keygen-wrapper"],
        "run_at_load": False,
        "sockets": {"Listeners": {"sock_service_name": "22222"}},
        "plist_dir": str(daemons),
    }


def _proc(argv, code: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        duration_ms=0,
    )


def test_ssh_include_comes_from_the_host_ssh_section(tmp_path: Path, home: Path) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    (host_dir / "host.yaml").write_text("{}\n", encoding="utf-8")
    profile = _profile(
        tmp_path,
        host={"ssh": {"include_glob": "ssh_config.d/*.conf", "retired_markers": ["Old block"]}},
    )
    config = home / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("# >>> Old block >>>\nInclude /old/*.conf\n# <<< Old block <<<\nHost x\n")

    lines: list[str] = []
    assert network_daemons.ssh_command(profile, ["--dry-run"], out=lines.append) == 0
    assert any("would write" in line for line in lines)
    assert "Include /old" in config.read_text()

    lines.clear()
    assert network_daemons.ssh_command(profile, [], out=lines.append) == 0
    assert any("written" in line for line in lines)
    text = config.read_text()
    assert f"Include {tmp_path / 'host' / 'ssh_config.d'}/*.conf" in text
    assert "/old/" not in text and "Host x" in text
    assert oct(config.stat().st_mode & 0o777) == "0o600"


def test_ssh_section_loads_from_host_yaml(tmp_path: Path, home: Path) -> None:
    host = tmp_path / "host"
    host.mkdir()
    (host / "host.yaml").write_text("ssh:\n  include_glob: /etc/example/*.conf\n")
    profile_file = tmp_path / "profile.yaml"
    profile_file.write_text(
        f"state_dir: {tmp_path / 'state'}\ncache_dir: {tmp_path / 'cache'}\n"
        "machine:\n  host_dir: host\n"
    )
    lines: list[str] = []
    assert network_daemons.ssh_command(load_profile(profile_file, export_env=False), [], out=lines.append) == 0
    assert "Include /etc/example/*.conf" in (home / ".ssh" / "config").read_text()


def test_ssh_command_missing_host_settings_raises(tmp_path: Path, home: Path) -> None:
    profile = PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"))
    with pytest.raises(network_daemons.NetworkCommandError):
        network_daemons.ssh_command(profile.model_copy(update={"host": None}), [])


def test_ssh_action_writes_include_and_stages_sshd_runbook_when_missing(tmp_path: Path, home: Path) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    (host_dir / "host.yaml").write_text("{}\n", encoding="utf-8")
    daemons, staging = tmp_path / "daemons", tmp_path / "staging"
    daemons.mkdir()
    profile = _profile(
        tmp_path,
        host={"ssh": {"include_glob": "ssh_config.d/*.conf"}, "staging_dir": str(staging)},
        services=[_sshd_service(daemons)],
    )
    calls = []

    def runner(argv):
        calls.append(list(argv))
        assert argv[0] != "/usr/bin/sudo"
        return _proc(argv, code=113)

    dry_lines: list[str] = []
    dry_rc = network_daemons.ssh_command(
        profile, ["--dry-run"], runner=runner, probe=lambda port: False, out=dry_lines.append
    )
    assert dry_rc == 0
    assert any("would write" in line for line in dry_lines)
    assert any("would stage root install steps" in line for line in dry_lines)
    assert not (home / ".ssh" / "config").exists() and not staging.exists()

    apply_lines: list[str] = []
    apply_rc = network_daemons.ssh_command(
        profile, [], runner=runner, probe=lambda port: False, out=apply_lines.append
    )
    assert apply_rc == 1
    assert f"Include {tmp_path / 'host' / 'ssh_config.d'}/*.conf" in (home / ".ssh" / "config").read_text()
    assert (staging / "org.macos-platform.sshd.plist").is_file()
    runbook = "\n".join(apply_lines)
    assert "/usr/bin/sudo /usr/bin/install -o root -g wheel -m 644" in runbook
    assert "system/org.macos-platform.sshd" in runbook
    assert not list(daemons.iterdir()) and all(argv[0] != "/usr/bin/sudo" for argv in calls)


def test_ssh_action_succeeds_when_sshd_is_current_loaded_and_listening(tmp_path: Path, home: Path) -> None:
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    spec_dict = _sshd_service(daemons)
    (daemons / "org.macos-platform.sshd.plist").write_bytes(render_plist_bytes(ServiceSpec.model_validate(spec_dict)))
    profile = _profile(tmp_path, host={"ssh": {"include_glob": "/etc/ssh.d/*.conf"}}, services=[spec_dict])
    probed = []
    lines: list[str] = []
    rc = network_daemons.ssh_command(
        profile,
        [],
        runner=lambda argv: _proc(argv, code=0),
        probe=lambda port: probed.append(port) or True,
        out=lines.append,
    )
    assert rc == 0 and probed == [22222]
    assert any("written" in line for line in lines)
    assert any("is current and listening" in line for line in lines)

    lines.clear()
    rc2 = network_daemons.ssh_command(
        profile, [], runner=lambda argv: _proc(argv, code=0), probe=lambda port: True, out=lines.append
    )
    assert rc2 == 0 and any("already present" in line for line in lines)


def test_sm02_client_only_step_reconciles_include_and_never_fails_sync_for_root_sshd(
    tmp_path: Path, home: Path,
) -> None:
    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    (host_dir / "host.yaml").write_text("{}\n", encoding="utf-8")
    daemons, staging = tmp_path / "daemons", tmp_path / "staging"
    daemons.mkdir()
    ssh_cfg = home / ".ssh" / "config"
    ssh_cfg.parent.mkdir(parents=True)
    legacy_text = "# >>> Legacy managed block >>>\nInclude /legacy/ssh/*.conf\n# <<< Legacy managed block <<<\nHost keep\n"
    ssh_cfg.write_text(legacy_text, encoding="utf-8")
    profile = _profile(
        tmp_path,
        host={
            "ssh": {
                "config": str(ssh_cfg),
                "include_glob": "ssh_config.d/*.conf",
                "retired_markers": ["Legacy managed block"],
            },
            "staging_dir": str(staging),
        },
        services=[_sshd_service(daemons)],
    )
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        assert argv[0] != "/usr/bin/sudo"
        return _proc(argv, code=113)

    # sshd needs root here (not loaded, not listening). The sync step must still reconcile the Include and exit 0.
    lines: list[str] = []
    assert network_daemons.ssh_command(
        profile, ["--client-only"], runner=runner, probe=lambda _: False, out=lines.append
    ) == 0
    updated = ssh_cfg.read_text(encoding="utf-8")
    assert "Legacy managed block" not in updated and "Host keep" in updated
    assert f"Include {tmp_path / 'host' / 'ssh_config.d'}/*.conf" in updated
    assert not any("runbook" in line or "sudo" in line for line in lines)
    assert not staging.exists() and all(argv[0] != "/usr/bin/sudo" for argv in calls)

    # --client-only combined with --dry-run stays read-only.
    before = ssh_cfg.read_text(encoding="utf-8")
    assert network_daemons.ssh_command(
        profile, ["--client-only", "--dry-run"], runner=runner, probe=lambda _: False, out=lambda _line: None
    ) == 0
    assert ssh_cfg.read_text(encoding="utf-8") == before


def test_sm02_ssh_phase_manifest_is_step_and_check_is_read_only(tmp_path: Path, home: Path) -> None:
    import yaml

    plugin_yaml = Path(__file__).resolve().parents[1] / "mactrl-plugin.yaml"
    plugin_doc = yaml.safe_load(plugin_yaml.read_text(encoding="utf-8"))
    yaml_phases = {p["name"]: p for p in plugin_doc["phases"]}
    code_phases = {p["name"]: p for p in network_daemons.wrapper_manifest()["phases"]}
    for phases in (yaml_phases, code_phases):
        step, probe = phases["ssh"], phases["ssh-sshd"]
        assert step["kind"] == "step" and probe["kind"] == "probe"
        assert step["argv"] == ["tailscale-lanproxy", "--config", "{profile}", "ssh", "--client-only"]
        assert probe["argv"] == ["tailscale-lanproxy", "--config", "{profile}", "ssh", "--check"]
        assert step["dry_run_args"] == probe["dry_run_args"] == ["--dry-run"]

    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    (host_dir / "host.yaml").write_text("{}\n", encoding="utf-8")
    daemons, staging = tmp_path / "daemons", tmp_path / "staging"
    daemons.mkdir()
    ssh_cfg = home / ".ssh" / "config"
    ssh_cfg.parent.mkdir(parents=True)
    legacy_text = "# >>> Legacy managed block >>>\nInclude /legacy/ssh/*.conf\n# <<< Legacy managed block <<<\nHost keep\n"
    ssh_cfg.write_text(legacy_text, encoding="utf-8")

    profile = _profile(
        tmp_path,
        host={
            "ssh": {
                "config": str(ssh_cfg),
                "include_glob": "ssh_config.d/*.conf",
                "retired_markers": ["Legacy managed block"],
            },
            "staging_dir": str(staging),
        },
        services=[_sshd_service(daemons)],
    )
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        assert argv[0] != "/usr/bin/sudo"
        return _proc(argv, code=113)

    # --check and --dry-run must both be 100% read-only (zero writes to ~/.ssh/config or staging).
    check_lines: list[str] = []
    assert network_daemons.ssh_command(profile, ["--check"], runner=runner, probe=lambda _: False, out=check_lines.append) == 1
    assert ssh_cfg.read_text(encoding="utf-8") == legacy_text and not staging.exists()

    dry_lines: list[str] = []
    assert network_daemons.ssh_command(profile, ["--dry-run"], runner=runner, probe=lambda _: False, out=dry_lines.append) == 0
    assert ssh_cfg.read_text(encoding="utf-8") == legacy_text and not staging.exists()

    # Apply mode replaces the retired block in ~/.ssh/config atomically and prints sshd runbook without ever running sudo.
    apply_lines: list[str] = []
    assert network_daemons.ssh_command(profile, [], runner=runner, probe=lambda _: False, out=apply_lines.append) == 1
    updated = ssh_cfg.read_text(encoding="utf-8")
    assert "Legacy managed block" not in updated and "Host keep" in updated
    assert f"Include {tmp_path / 'host' / 'ssh_config.d'}/*.conf" in updated
    assert any("sshd" in line for line in apply_lines)
    assert all(argv[0] != "/usr/bin/sudo" for argv in calls)
