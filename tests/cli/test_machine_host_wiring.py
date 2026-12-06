"""Host (L7) and containers (L9) wiring: profile sections, domain adapters, runbook, update lock, host commands."""

from __future__ import annotations

import errno
import fcntl
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from machine_fakes import FakeRunner, make_profile, result
from mpcli import phases
from mpcli.main import app, run_apply, run_doctor
from mpcli.manifest import build_adapters, load_profile
from mpcli.phases import PhaseSpec, coerce_result


def _write(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _profile(tmp_path, **fields):
    return _write(tmp_path / "profile.json", {"state_dir": str(tmp_path / "state"),
                                              "cache_dir": str(tmp_path / "cache"), **fields})


def test_host_settings_load_from_the_host_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    host = tmp_path / "host"
    host.mkdir()
    (host / "host.yaml").write_text('anchor:\n  app_path: "/Applications/Example Host.app"\n  executable_name: example-host\n')
    profile = load_profile(_profile(tmp_path, machine={"host_dir": "host"}))
    assert profile.machine.host_dir == str(host)
    assert str(profile.host.anchor.executable) == "/Applications/Example Host.app/Contents/MacOS/example-host"
    inline = load_profile(_profile(tmp_path, machine={"host_dir": "host"}, host={"anchor": {"executable_name": "x"}}))
    assert inline.host.anchor.executable_name == "x"


def test_adapters_are_grouped_by_launchd_domain_with_anchor_identity(tmp_path, monkeypatch):
    created = []

    class Recorder:
        def __init__(self, plist_dir, **kwargs):
            created.append((Path(plist_dir), kwargs))

    monkeypatch.setattr("mpcli.manifest.LaunchdAdapter", Recorder)
    services = [{"label": "org.example.agent", "program_arguments": ["/bin/true"]},
                {"label": "org.example.daemon", "program_arguments": ["/bin/true"], "domain": "system"}]
    profile = load_profile(_profile(tmp_path, services=services,
                                    host={"anchor": {"app_path": "/Applications/A.app", "executable_name": "a"}}))
    build_adapters(profile, runner=FakeRunner())
    by_domain = {kwargs["domain"]: (plist_dir, kwargs) for plist_dir, kwargs in created}
    assert by_domain["system"][0] == Path("/Library/LaunchDaemons").resolve()
    assert by_domain["system"][1]["managed_labels"] == ["org.example.daemon"]
    assert by_domain["gui"][1]["anchor_executables"] == ["/Applications/A.app/Contents/MacOS/a"]
    assert callable(by_domain["gui"][1]["dependents_probe"])


def test_system_jobs_are_check_only_and_produce_a_privileged_runbook(tmp_path):
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    staging = tmp_path / "staging"
    services = [{"label": "org.example.daemon", "program_arguments": ["/usr/sbin/sshd", "-D"], "domain": "system",
                 "plist_dir": str(daemons)}]
    path = _profile(tmp_path, services=services, host={"staging_dir": str(staging)})
    fake = FakeRunner().on("/bin/launchctl", "print", reply=result([], returncode=113, stderr="Could not find service"))
    report = run_apply(path, runner=fake)
    assert report["ok"] is False
    runbook = report["reports"][0]["privileged_runbook"]
    assert "/usr/bin/sudo /usr/bin/install -o root -g wheel -m 644" in runbook
    assert (staging / "org.example.daemon.plist").is_file() and not list(daemons.iterdir())
    assert not fake.ran("/bin/launchctl", "bootstrap")


def test_doctor_accepts_program_with_relative_argv0(tmp_path):
    services = [{"label": "org.example.p", "program": "/bin/sh", "program_arguments": ["sh", "-c", "true"]},
                {"label": "org.example.bad", "program_arguments": ["relative-tool"]}]
    findings = {f["check"]: f["ok"] for f in run_doctor(_profile(tmp_path, services=services))["findings"]}
    assert "service:org.example.p:program" not in findings
    assert findings["service:org.example.bad:program"] is False


def test_external_plugin_sections_validate_and_reject_unknown_fields(tmp_path):
    profile = load_profile(_profile(
        tmp_path,
        external_phases=[{"name": "ext-sync", "argv": ["/bin/true"], "after": "python"}],
        external_commands={"ext": {"argv": ["/bin/true"]}},
        external_inventory=[{"name": "ext", "argv": ["/bin/true"]}],
    ))
    assert profile.external_phases[0].name == "ext-sync"
    assert "ext" in profile.external_commands
    assert profile.external_inventory[0].name == "ext"
    with pytest.raises(Exception):
        load_profile(_profile(tmp_path, containers={"project_prefix": "mp-"}))


def test_sync_holds_the_update_lock_while_phases_run(tmp_path, monkeypatch):
    lock = tmp_path / "update.lock"
    observed = []

    def probe(profile, *, dry_run):
        fd = os.open(lock, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed.append(False)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError as exc:
            observed.append(exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN))
        finally:
            os.close(fd)
        return {"status": "ok"}

    monkeypatch.setattr("mpcli.phases.resolve_target", lambda target: probe)
    monkeypatch.setattr(phases, "PHASES", (PhaseSpec("probe", "x:y", "step"),))
    monkeypatch.setattr(phases, "PHASE_NAMES", frozenset({"probe"}))
    path = _profile(tmp_path, machine={"update_lock": str(lock)})
    assert CliRunner().invoke(app, ["sync", "--profile", str(path)]).exit_code == 0
    assert observed == [True]


def test_host_and_containers_results_are_coerced():
    class Host:
        ok, changed, notes, failures, privileged_runbook = False, False, ["note"], ["no grant"], "sudo x"

    result_ = coerce_result("host", Host())
    assert (result_.status, result_.message, result_.actions) == ("failed", "no grant", ("note",))
    assert result_.details["privileged_runbook"] == "sudo x"

    class Step:
        name, status, detail = "pull", "changed", "gateway"

    class Containers:
        ok, error, steps = True, None, [Step()]

    assert coerce_result("docker", Containers()).actions == ("pull changed gateway",)


def test_registry_points_at_the_host_entry_points():
    targets = {spec.name: spec.target for spec in phases.PHASES}
    assert targets["host"] == "mpcli.host:run_host_sync" and targets["restart-stale"] == "mphost.phase:run_stale_phase"
    kinds = {spec.name: spec.kind for spec in phases.PHASES}
    assert kinds["host"] == "probe" and targets["tmux"] == "mphost.phase:run_tmux_phase"


def test_anchor_check_and_tmux_migration_dry_run(tmp_path, monkeypatch):
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    app_dir = tmp_path / "Host.app"
    executable = app_dir / "Contents" / "MacOS" / "host"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"anchor")
    host = tmp_path / "host"
    (host).mkdir()
    (host / "host.yaml").write_text(f"anchor:\n  app_path: {app_dir}\n  executable_name: host\n"
                                     f"tmux:\n  label: org.example.tmux\n  plist_dir: {tmp_path / 'agents'}\n")
    services = [{"label": "org.example.tmux", "program_arguments": [str(executable), "--", "/bin/tmux"],
                 "environment_variables": {"LANG": "C"}}]
    path = _profile(tmp_path, machine={"host_dir": "host"}, services=services)
    fake = FakeRunner().on("/usr/bin/codesign")
    checked = CliRunner().invoke(app, ["anchor", "check", "--profile", str(path), "--json"], obj=fake)
    assert checked.exit_code == 0 and json.loads(checked.output)["status"] == "ok"
    migrated = CliRunner().invoke(app, ["tmux-migrate", "--profile", str(path), "--dry-run", "--json"], obj=fake)
    action = json.loads(migrated.output)["actions"][0]
    assert migrated.exit_code == 0 and "org.example.tmux.migrate" in action and "tmux-migrate --run-here" in action
    assert not (tmp_path / "state" / "machine" / "host" / "tmux-job.json").exists()


def test_machine_paths_resolve_relative_to_the_profile(tmp_path):
    profile = load_profile(_profile(
        tmp_path,
        machine={"packages_dir": "pk", "shell_dir": "sh", "host_dir": "hs", "update_lock": "state/u.lock"},
    ))
    assert profile.machine.packages_dir == str(tmp_path / "pk")
    assert profile.machine.shell_dir == str(tmp_path / "sh")
    assert profile.machine.host_dir == str(tmp_path / "hs")
    assert profile.machine.update_lock == str(tmp_path / "state" / "u.lock")


def test_host_check_runs_full_probe_and_passes_runner(tmp_path, monkeypatch):
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    app_dir = tmp_path / "Host.app"
    executable = app_dir / "Contents" / "MacOS" / "host"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"anchor")
    host = tmp_path / "host"
    host.mkdir()
    (host / "host.yaml").write_text(f"anchor:\n  app_path: {app_dir}\n  executable_name: host\n")
    path = _profile(tmp_path, machine={"host_dir": "host"})
    fake = FakeRunner().on("/usr/bin/codesign")
    captured = []

    def fake_probe(settings, *, adapter_factory=None, **kwargs):
        from mphost.anchor_app import ProbeResult

        assert adapter_factory is not None
        adapter = adapter_factory(tmp_path)
        captured.append(adapter._runner)
        return ProbeResult("granted", f"{settings.app} can read target")

    monkeypatch.setattr("mpcli.host.probe_full_disk_access", fake_probe)
    out = CliRunner().invoke(app, ["host", "--check", "--profile", str(path), "--json"], obj=fake)
    assert out.exit_code == 0 and captured == [fake]
    payload = json.loads(out.output)
    assert payload["status"] == "ok" and any("can read target" in a for a in payload["actions"])


def test_host_tmux_rebuild_alias_forwards_to_tmux_migration(tmp_path, monkeypatch):
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    app_dir = tmp_path / "Host.app"
    executable = app_dir / "Contents" / "MacOS" / "host"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"anchor")
    host = tmp_path / "host"
    host.mkdir()
    (host / "host.yaml").write_text(f"anchor:\n  app_path: {app_dir}\n  executable_name: host\n"
                                     f"tmux:\n  label: org.example.tmux\n  plist_dir: {tmp_path / 'agents'}\n")
    services = [{"label": "org.example.tmux", "program_arguments": [str(executable), "--", "/bin/tmux"]}]
    path = _profile(tmp_path, machine={"host_dir": "host"}, services=services)
    out = CliRunner().invoke(app, ["host", "tmux-rebuild", "--dry-run", "--profile", str(path), "--json"],
                             obj=FakeRunner())
    assert out.exit_code == 0 and json.loads(out.output)["name"] == "tmux-migrate"


def test_restart_stale_command_supports_stale_pid_and_profile_mode(tmp_path):
    gone = tmp_path / "replaced-bin"
    live = tmp_path / "live-bin"
    live.write_bytes(b"ok")
    live_ino = live.stat().st_ino
    fake = (FakeRunner()
            .on("/usr/sbin/lsof", "-a", "-p", "111", reply=f"p111\ni999\nn{gone}\n")
            .on("/usr/sbin/lsof", "-a", "-p", "222", reply=f"p222\ni{live_ino}\nn{live}\n"))
    stale_out = CliRunner().invoke(app, ["restart-stale", "--stale-pid", "111", "--json"], obj=fake)
    assert stale_out.exit_code == 0 and json.loads(stale_out.output)["details"]["stale"] is True
    intact_out = CliRunner().invoke(app, ["restart-stale", "--stale-pid", "222", "--json"], obj=fake)
    assert intact_out.exit_code == 1 and json.loads(intact_out.output)["details"]["stale"] is False
    # Profile dry-run mode runs through mphost.phase.run_stale_phase with the injected runner.
    path = _profile(tmp_path, services=[{"label": "org.example.svc", "program_arguments": [str(live)],
                                         "plist_dir": str(tmp_path / "agents")}])
    fake2 = FakeRunner().on("/bin/launchctl", "print", reply=result([], returncode=113, stderr="Could not find service"))
    prof_out = CliRunner().invoke(app, ["restart-stale", "--profile", str(path), "--dry-run", "--json"], obj=fake2)
    assert prof_out.exit_code == 0 and json.loads(prof_out.output)["status"] == "ok"

