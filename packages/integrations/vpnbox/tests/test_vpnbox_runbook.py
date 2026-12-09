"""VPNBox privileged runbook integration tests (temp HOME, fake tools)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mpcore.launchd import PrivilegedStep, ServiceSpec, render_runbook
from mpcore.process import ProcessResult
from vpnbox import manage as vpnbox_manage


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    return home_dir


def _proc(argv, code: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        duration_ms=0,
    )


def test_vpnbox_runbook_resolves_host_relative_paths_and_runs_nothing(tmp_path: Path, home: Path) -> None:
    profiles_file = tmp_path / "host" / "vpnbox" / "profiles.conf"
    profiles_file.parent.mkdir(parents=True)
    profiles_file.write_text(
        "work | https://vpn.example.invalid | | 192.0.2 | host.example.invalid:22 | Work\n",
        encoding="utf-8",
    )
    staging = tmp_path / "staging"
    spec = ServiceSpec(
        label="org.macos-platform.vpnbox",
        program_arguments=[
            "/usr/bin/python3",
            "/usr/local/libexec/macos-platform/vpnbox/daemon.py",
            "/usr/local/libexec/macos-platform/vpnbox/profiles.conf",
        ],
        domain="system",
    )
    steps = vpnbox_manage.install_steps(spec, profiles_file=profiles_file, staging_dir=staging)
    names = list(vpnbox_manage.tunnel_profiles(profiles_file))
    creds = vpnbox_manage.credential_steps(names, account="alice")
    runbook = render_runbook([*steps, *creds])
    assert names == ["work"]
    assert (staging / "org.macos-platform.vpnbox.plist").is_file()
    assert "/usr/bin/sudo /bin/launchctl bootstrap system /Library/LaunchDaemons/org.macos-platform.vpnbox.plist" in runbook
    assert "vpnbox-work" in runbook and "set-credential work --account alice" in runbook


def test_vpnbox_uninstall_steps_renders_bootout_runbook(tmp_path: Path, home: Path) -> None:
    profiles_file = tmp_path / "host" / "vpnbox" / "profiles.conf"
    profiles_file.parent.mkdir(parents=True)
    profiles_file.write_text(
        "work | https://vpn.example.invalid | | 192.0.2 | host.example.invalid:22 | Work\n",
        encoding="utf-8",
    )
    spec = ServiceSpec(
        label="org.macos-platform.vpnbox",
        program_arguments=[
            "/usr/bin/python3",
            "/usr/local/libexec/macos-platform/vpnbox/daemon.py",
            "/usr/local/libexec/macos-platform/vpnbox/profiles.conf",
        ],
        domain="system",
    )
    steps = vpnbox_manage.uninstall_steps(
        spec,
        profiles_file=profiles_file,
        runner=lambda argv: _proc(argv, code=0),
    )
    runbook = render_runbook(steps)
    assert "bootout system/org.macos-platform.vpnbox" in runbook
    assert all(isinstance(step, PrivilegedStep) for step in steps)
