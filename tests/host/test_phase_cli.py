"""Host phase entry point and the launchd-facing CLI guards."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from mpcore.launchd import LaunchdAdapter

from mphost.__main__ import app
from mphost.phase import run_phase
from mphost.settings import AnchorAppSettings, HostSettings, TmuxAnchorSettings, load_host_settings
from mphost_fakes import FakeLaunchctl, result


def _settings(tmp_path: Path) -> HostSettings:
    payload = tmp_path / "payload"
    payload.write_bytes(b"#!/bin/sh\n")
    payload.chmod(0o755)
    return HostSettings(
        anchor=AnchorAppSettings(app_path=str(tmp_path / "Applications" / "Example Host.app"),
                                 executable_name="example-host", payload=str(payload)),
        tmux=TmuxAnchorSettings(label="org.example.tmux", socket="mp-test-phase", plist_dir=str(tmp_path / "agents"),
                                retired_labels=["org.example.old-tmux"]),
    )


def test_dry_run_reports_without_installing_or_probing(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.tmux"] = 70
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if argv[1:3] == ["-L", "mp-test-phase"]:
            return result(argv, rc=1, stderr=b"no server running")
        return result(argv)

    outcome = run_phase(None, dry_run=True, settings=settings, runner=runner,
                        adapter_factory=lambda d: LaunchdAdapter(d, runner=fake, uid=501))
    assert outcome.ok and not outcome.changed
    assert outcome.notes[0].startswith("would install")
    assert not settings.anchor.app.exists()
    assert not any(call[0].endswith("codesign") for call in calls)
    assert not any(call[1] == "bootstrap" for call in fake.calls)


def test_profile_attribute_supplies_settings(tmp_path: Path) -> None:
    class Profile:
        host = _settings(tmp_path).model_dump()

    outcome = run_phase(Profile(), dry_run=True, runner=lambda argv: result(argv, rc=1),
                        adapter_factory=lambda d: LaunchdAdapter(d, runner=FakeLaunchctl(), uid=501))
    assert outcome.ok and "would install" in outcome.notes[0]


def test_settings_file_round_trip_and_cli_guards(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "host.json"
    path.write_text(json.dumps(_settings(tmp_path).model_dump()))
    assert load_host_settings(path).tmux.label == "org.example.tmux"
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"label": "org.example.tmux", "program_arguments": ["/usr/bin/true"]}))
    runner = CliRunner()
    refused = runner.invoke(app, ["tmux-migrate", "--settings", str(path), "--job", str(job)])
    assert refused.exit_code != 0 and "--run-here" in refused.output
    monkeypatch.setenv("TMUX", "/tmp/tmux-501/default,1,0")
    inside = runner.invoke(app, ["tmux-migrate", "--settings", str(path), "--job", str(job), "--run-here"])
    assert inside.exit_code != 0 and "inside one of its panes" in inside.output


def test_stale_pid_cli_flag_and_subcommand(monkeypatch) -> None:
    import mphost.__main__ as cli_mod

    monkeypatch.setattr(cli_mod, "stale_executable", lambda pid: "/gone/py" if pid == 42 else None)
    runner = CliRunner()
    assert runner.invoke(app, ["--stale-pid", "42"]).exit_code == 0
    assert runner.invoke(app, ["--stale-pid", "99"]).exit_code == 1
    assert runner.invoke(app, ["stale-pid", "42"]).exit_code == 0
    assert runner.invoke(app, ["stale-pid", "99"]).exit_code == 1


def test_run_phase_prints_unanchored_process_name_and_removes_leftover_retired_app(tmp_path: Path, monkeypatch) -> None:
    import plistlib
    import mphost.phase as phase_mod

    apps = tmp_path / "Applications"
    retired_app = apps / "Old Host.app"
    (retired_app / "Contents" / "MacOS").mkdir(parents=True)
    with (retired_app / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleIdentifier": "org.example.old-host"}, handle)
    active_app = apps / "Example Host.app"
    (active_app / "Contents" / "MacOS").mkdir(parents=True)
    (active_app / "Contents" / "MacOS" / "example-host").write_bytes(b"#!/bin/sh\n")
    (active_app / "Contents" / "MacOS" / "example-host").chmod(0o755)
    payload = tmp_path / "payload"
    payload.write_bytes(b"#!/bin/sh\n")
    payload.chmod(0o755)

    settings = HostSettings(
        anchor=AnchorAppSettings(app_path=str(active_app), executable_name="example-host", payload=str(payload)),
        tmux=TmuxAnchorSettings(
            label="org.example.tmux", socket="mp-test-phase", plist_dir=str(tmp_path / "agents"),
            retired_labels=["org.example.old-tmux"], retired_apps=[str(retired_app)],
        ),
    )
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.tmux"] = 70

    def runner(argv):
        if argv[0] == "/usr/bin/codesign":
            return result(argv, stderr=b"Identifier=org.example.host\nCDHash=abc\n")
        if argv[1:3] == ["-L", "mp-test-phase"]:
            return result(argv, stdout=b"555\n")
        if argv[0] == "/bin/ps":
            return result(argv, stdout=b"333 1 /usr/sbin/sshd\n555 333 /opt/homebrew/bin/tmux\n")
        return result(argv)

    monkeypatch.setattr(phase_mod, "probe_full_disk_access",
                        lambda *a, **kw: type("P", (), {"verdict": "granted", "detail": "ok"})())
    import mphost.anchors as anchors_mod
    real_owner = anchors_mod.tmux_tree_owner
    monkeypatch.setattr(phase_mod, "tmux_tree_owner",
                        lambda server, anchors, table=None: real_owner(server, anchors, responsible=lambda _: 333, table=table))
    real_remove = anchors_mod.remove_retired_app
    monkeypatch.setattr(
        phase_mod,
        "remove_retired_app",
        lambda app, *, keep, applications_dir, table, reset: real_remove(
            app, keep=keep, applications_dir=applications_dir, table=table, exe=lambda _: "/bin/zsh", reset=reset
        ),
    )

    outcome = run_phase(None, dry_run=False, settings=settings, runner=runner,
                        adapter_factory=lambda d: LaunchdAdapter(d, runner=fake, uid=501))
    assert outcome.ok and outcome.changed
    assert any("(sshd)" in note for note in outcome.notes), outcome.notes
    assert not retired_app.exists()
    assert any("retired app" in note and "removed" in note for note in outcome.notes)

