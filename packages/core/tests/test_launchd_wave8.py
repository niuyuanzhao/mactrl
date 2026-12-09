"""Daemons, sockets, throttle, anchored SIGHUP restarts and privileged runbook steps for mpcore.launchd."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import plistlib

from pydantic import ValidationError
import pytest

from mpcore import launchd
from mpcore.launchd import (
    LaunchdAdapter,
    ServiceSpec,
    _plist_dict_to_spec,
    is_anchored,
    privileged_install_steps,
    privileged_uninstall_steps,
    render_plist_bytes,
    render_runbook,
    stage_system_plist,
)
from mpcore.process import ProcessResult
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem

ANCHOR = "/Applications/Platform Host.app/Contents/MacOS/platform-host"


def _result(argv: Sequence[str], *, stdout: bytes = b"", stderr: bytes = b"", rc: int | None = 0) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=stdout, stderr=stderr, timed_out=False, duration_ms=0.0)


class FakeLaunchctl:
    """In-memory launchctl: labels map to (pid or None, loaded ProgramArguments)."""

    def __init__(self, domain: str = "gui/501") -> None:
        self.domain = domain
        self.jobs: dict[str, tuple[int | None, list[str] | None]] = {}
        self.calls: list[list[str]] = []
        self.next_pid = 1000

    def __call__(self, argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        self.calls.append(cmd)
        sub = cmd[1]
        if sub == "print":
            job = self.jobs.get(cmd[2])
            if job is None:
                return _result(cmd, stderr=b"Could not find service", rc=3)
            pid, args = job
            text = "state = running\n" if pid else "state = waiting\n"
            if pid:
                text += f"pid = {pid}\n"
            if args is not None:
                text += "\targuments = {\n" + "".join(f"\t\t{a}\n" for a in args) + "\t}\n"
            return _result(cmd, stdout=text.encode())
        if sub == "bootstrap":
            data = plistlib.loads(Path(cmd[3]).read_bytes())
            on_demand = data.get("KeepAlive") is False and ("Sockets" in data or "StartInterval" in data)
            self.next_pid += 1
            self.jobs[f"{cmd[2]}/{data['Label']}"] = (None if on_demand else self.next_pid, data["ProgramArguments"])
            return _result(cmd)
        if sub == "bootout":
            self.jobs.pop(cmd[2], None)
            return _result(cmd)
        if sub in ("kickstart", "kill"):
            return _result(cmd)
        raise AssertionError(f"unexpected launchctl call {cmd}")


def _sshd_spec() -> ServiceSpec:
    return ServiceSpec(
        label="org.example.sshd-alt",
        domain="system",
        program="/usr/libexec/sshd-keygen-wrapper",
        program_arguments=["sshd-keygen-wrapper"],
        run_at_load=False,
        sockets={"Listeners": {"sock_service_name": "22222"}},
        inetd_compatibility={"wait": False, "instances": 42},
        stderr_path="/tmp/sshd-alt.err",
        posix_spawn_type="Interactive",
        materialize_dataless_files=True,
    )


def test_inetd_daemon_renders_legacy_keys_and_round_trips(tmp_path: Path) -> None:
    spec = _sshd_spec()
    parsed = plistlib.loads(render_plist_bytes(spec))
    assert parsed == {
        "Label": "org.example.sshd-alt",
        "Program": "/usr/libexec/sshd-keygen-wrapper",
        "ProgramArguments": ["sshd-keygen-wrapper"],
        "RunAtLoad": False,
        "KeepAlive": False,
        "Sockets": {"Listeners": {"SockServiceName": "22222"}},
        "inetdCompatibility": {"Wait": False, "Instances": 42},
        "StandardErrorPath": "/tmp/sshd-alt.err",
        "POSIXSpawnType": "Interactive",
        "MaterializeDatalessFiles": True,
    }
    assert _plist_dict_to_spec(parsed, tmp_path, "system") == spec.model_copy(update={"plist_dir": str(tmp_path)})
    # Negative control: the domain is adapter metadata, so reading the plist as a gui job differs.
    assert _plist_dict_to_spec(parsed, tmp_path) != spec.model_copy(update={"plist_dir": str(tmp_path)})


def test_throttle_and_socket_list_forms_round_trip(tmp_path: Path) -> None:
    spec = ServiceSpec(
        label="org.example.tmux",
        program_arguments=[ANCHOR, "--", "/usr/bin/true"],
        keep_alive=True,
        throttle_interval=10,
        environment_variables={"LANG": "en_US.UTF-8"},
        sockets={"Control": [
            {"sock_path_name": "/tmp/example.sock", "sock_path_mode": 0o600},
            {"sock_service_name": "15000", "sock_node_name": "127.0.0.1", "sock_type": "stream", "sock_family": "IPv4"},
        ]},
        plist_dir=str(tmp_path),
    )
    parsed = plistlib.loads(render_plist_bytes(spec))
    assert parsed["ThrottleInterval"] == 10
    assert parsed["Sockets"]["Control"] == [
        {"SockPathName": "/tmp/example.sock", "SockPathMode": 0o600},
        {"SockServiceName": "15000", "SockNodeName": "127.0.0.1", "SockType": "stream", "SockFamily": "IPv4"},
    ]
    assert _plist_dict_to_spec(parsed, tmp_path) == spec


@pytest.mark.parametrize("bad", [
    {"sockets": {"Listeners": {}}},
    {"sockets": {"Listeners": {"sock_service_name": "1", "sock_path_name": "/tmp/x"}}},
    {"sockets": {"Listeners": []}},
    {"inetd_compatibility": {"wait": False}},
    {"throttle_interval": 0},
    {"program": "relative/path"},
    {"domain": "user"},
])
def test_invalid_launchd_extensions_are_rejected(bad: dict) -> None:
    with pytest.raises(ValidationError):
        ServiceSpec(label="org.example.bad", program_arguments=["/usr/bin/true"], **bad)


def test_system_domain_adapter_observes_without_root_and_refuses_mutation(tmp_path: Path, monkeypatch) -> None:
    fake = FakeLaunchctl("system")
    spec = _sshd_spec()
    adapter = LaunchdAdapter(tmp_path, runner=fake, domain="system", managed_labels=[spec.label])
    assert adapter.domain == "system"
    assert adapter.inspect() == []
    assert fake.calls == [["/bin/launchctl", "print", f"system/{spec.label}"]]
    monkeypatch.setattr(launchd.os, "geteuid", lambda: 501)
    action = PlanAction(op="add", id=spec.label, reason="test", payload=spec)
    with pytest.raises(PermissionError, match="privileged_install_steps"):
        adapter.apply_action(action)
    assert not (tmp_path / f"{spec.label}.plist").exists()
    gui = LaunchdAdapter(tmp_path, runner=fake, uid=501, managed_labels=[spec.label])
    with pytest.raises(ValueError, match="targets the system domain"):
        gui.apply_action(action)


def test_system_domain_on_demand_socket_job_converges_as_root(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(launchd.os, "geteuid", lambda: 0)
    fake = FakeLaunchctl("system")
    spec = _sshd_spec()
    adapter = LaunchdAdapter(tmp_path, runner=fake, domain="system", managed_labels=[spec.label])
    report = Reconciler().apply(adapter, [ResourceItem(id=spec.label, desired_state=spec)])
    assert report.verified, report.errors
    assert ["/bin/launchctl", "bootstrap", "system", str(tmp_path / f"{spec.label}.plist")] in fake.calls
    # A socket-activated job waits without a PID; kicking it would be wrong.
    assert not any(call[1] == "kickstart" for call in fake.calls)


def test_manual_non_anchored_oneshot_job_is_not_kickstarted_on_apply(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    spec = ServiceSpec(
        label="org.example.manual-oneshot",
        program_arguments=["/usr/bin/true"],
        run_at_load=False,
        keep_alive=False,
        plist_dir=str(tmp_path),
    )
    # bootstrap leaves a manual oneshot waiting with no PID.
    orig_bootstrap = fake.__call__

    def fake_launchctl(argv):
        if argv[1] == "bootstrap":
            data = plistlib.loads(Path(argv[3]).read_bytes())
            fake.calls.append(list(argv))
            fake.jobs[f"{argv[2]}/{data['Label']}"] = (None, data["ProgramArguments"])
            return _result(argv)
        return orig_bootstrap(argv)

    adapter = LaunchdAdapter(tmp_path, runner=fake_launchctl, uid=501, managed_labels=[spec.label])
    report = Reconciler().apply(adapter, [ResourceItem(id=spec.label, desired_state=spec)])
    assert report.verified, report.errors
    assert any(c[1] == "bootstrap" for c in fake.calls)
    assert not any(c[1] == "kickstart" for c in fake.calls)


def _anchored_spec(tmp_path: Path, *tail: str) -> ServiceSpec:
    return ServiceSpec(label="org.example.web", program_arguments=[ANCHOR, "--", "/usr/bin/python3", *tail],
                       keep_alive=True, plist_dir=str(tmp_path))


def test_is_anchored_requires_declared_anchor_and_excludes_once_jobs(tmp_path: Path) -> None:
    spec = _anchored_spec(tmp_path, "-m", "web")
    assert is_anchored(spec, {ANCHOR})
    assert not is_anchored(spec, set())
    once = spec.model_copy(update={"program_arguments": [ANCHOR, "--once", "--", "/usr/bin/true"]})
    assert not is_anchored(once, {ANCHOR})
    pre = spec.model_copy(update={"program_arguments": [ANCHOR, "--pre", "/usr/bin/true", "--", "/usr/bin/true"]})
    assert is_anchored(pre, {ANCHOR})


def test_restart_sends_sighup_to_running_anchor_and_never_kills_it(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    spec = _anchored_spec(tmp_path, "-m", "web")
    (tmp_path / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec))
    fake.jobs[f"gui/501/{spec.label}"] = (4242, spec.program_arguments)
    adapter = LaunchdAdapter(tmp_path, runner=fake, uid=501, anchor_executables=[ANCHOR])
    assert adapter.restart(spec.label) == "sighup"
    assert fake.calls[-1] == ["/bin/launchctl", "kill", "SIGHUP", f"gui/501/{spec.label}"]
    assert not any("-k" in call for call in fake.calls)
    # Anchor loaded but not running: start it without -k.
    fake.jobs[f"gui/501/{spec.label}"] = (None, spec.program_arguments)
    assert adapter.restart(spec.label) == "kickstart"
    assert fake.calls[-1] == ["/bin/launchctl", "kickstart", f"gui/501/{spec.label}"]
    # Negative control: without the anchor declaration the same job would be killed and restarted.
    plain = LaunchdAdapter(tmp_path, runner=fake, uid=501)
    assert plain.restart(spec.label) == "kickstart-kill"
    assert fake.calls[-1] == ["/bin/launchctl", "kickstart", "-k", f"gui/501/{spec.label}"]


def _deploy_changed_definition(tmp_path: Path, **adapter_kwargs) -> tuple[FakeLaunchctl, LaunchdAdapter, ServiceSpec]:
    fake = FakeLaunchctl()
    old = _anchored_spec(tmp_path, "-m", "web", "--old")
    new = _anchored_spec(tmp_path, "-m", "web", "--new")
    (tmp_path / f"{old.label}.plist").write_bytes(render_plist_bytes(old))
    fake.jobs[f"gui/501/{old.label}"] = (777, old.program_arguments)
    adapter = LaunchdAdapter(tmp_path, runner=fake, uid=501, managed_labels=[new.label],
                             anchor_executables=[ANCHOR], **adapter_kwargs)
    Reconciler().apply(adapter, [ResourceItem(id=new.label, desired_state=new)])
    return fake, adapter, new


@pytest.mark.parametrize("probe", [lambda label, pid: 3, None])
def test_definition_change_with_outside_dependents_is_written_but_not_loaded(tmp_path: Path, probe) -> None:
    fake, adapter, new = _deploy_changed_definition(tmp_path, dependents_probe=probe)
    assert not any(call[1] in ("bootout", "bootstrap", "kickstart") for call in fake.calls)
    assert plistlib.loads((tmp_path / f"{new.label}.plist").read_bytes())["ProgramArguments"][-1] == "--new"
    deferred = adapter.deferred[new.label]
    assert deferred.anchor_pid == 777 and deferred.dependents == (3 if probe else None)
    assert adapter.verify([ResourceItem(id=new.label, desired_state=new)]) is False
    # A later run still sees the old loaded arguments as drift instead of claiming convergence.
    fresh = LaunchdAdapter(tmp_path, runner=fake, uid=501, managed_labels=[new.label], anchor_executables=[ANCHOR])
    assert fresh.inspect() == [ResourceItem(id=new.label, desired_state=None)]


@pytest.mark.parametrize("kwargs", [
    {"dependents_probe": lambda label, pid: 0},
    {"dependents_probe": lambda label, pid: 5, "force_reload": ["org.example.web"]},
])
def test_definition_change_replaces_anchor_only_when_safe_or_forced(tmp_path: Path, kwargs) -> None:
    fake, adapter, new = _deploy_changed_definition(tmp_path, **kwargs)
    subs = [call[1] for call in fake.calls]
    assert subs.index("bootout") < subs.index("bootstrap")
    assert adapter.deferred == {}
    assert adapter.verify([ResourceItem(id=new.label, desired_state=new)]) is True


def test_run_transient_loads_waits_and_always_unloads(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    ticks = iter([False, False, True])
    adapter = LaunchdAdapter(tmp_path, runner=fake, uid=501, sleep=lambda s: None)
    spec = ServiceSpec(label="org.example.probe", program_arguments=[ANCHOR, "--once", "--", "/usr/bin/true"])
    assert adapter.run_transient(spec, until=lambda: next(ticks), timeout=5) is True
    assert [c[1] for c in fake.calls if c[1] != "print"] == ["bootout", "bootstrap", "bootout"]
    assert not (tmp_path / "org.example.probe.plist").exists()
    now = [0.0]

    def tick(seconds: float) -> None:
        now[0] += seconds

    timed = LaunchdAdapter(tmp_path, runner=fake, uid=501, sleep=tick, clock=lambda: now[0])
    assert timed.run_transient(spec, until=lambda: False, timeout=1.0) is False
    assert fake.calls[-1][1] == "bootout" and f"gui/501/{spec.label}" not in fake.jobs


def test_privileged_steps_and_runbook_are_explicit_root_commands(tmp_path: Path) -> None:
    spec = _sshd_spec()
    staged = stage_system_plist(spec, tmp_path / "staging")
    assert staged.read_bytes() == render_plist_bytes(spec)
    steps = privileged_install_steps(spec, staged)
    dest = f"/Library/LaunchDaemons/{spec.label}.plist"
    assert [step.argv for step in steps] == [
        ("/usr/bin/sudo", "/usr/bin/install", "-o", "root", "-g", "wheel", "-m", "644", str(staged), dest),
        ("/usr/bin/sudo", "/bin/launchctl", "bootout", f"system/{spec.label}"),
        ("/usr/bin/sudo", "/bin/launchctl", "print", f"system/{spec.label}"),
        ("/usr/bin/sudo", "/bin/launchctl", "bootstrap", "system", dest),
    ]
    text = render_runbook(steps)
    assert f"while /usr/bin/sudo /bin/launchctl print system/{spec.label} >/dev/null 2>&1; do sleep 0.5; done" in text
    assert "|| true" not in text
    assert [s.argv[-1] for s in privileged_uninstall_steps(spec)] == [f"system/{spec.label}", dest]
    with pytest.raises(ValueError):
        privileged_install_steps(spec.model_copy(update={"domain": "gui"}), staged)


def test_read_plist_dict_and_launchd_inspect_tolerate_malformed_xml_comments(tmp_path: Path) -> None:
    from mpcore.fs import read_plist_dict
    from mpcore.launchd import plist_matches_spec

    # Real macOS plists tolerated by CFPropertyList can contain `--` inside XML comments,
    # which raises xml.parsers.expat.ExpatError under Python's plistlib.
    bad_comment_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict>'
        b'<!-- git config --get core.trustctime -->'
        b'<key>Label</key><string>com.local.legacy</string>'
        b'</dict></plist>\n'
    )
    bad_plist = tmp_path / "com.local.legacy.plist"
    bad_plist.write_bytes(bad_comment_xml)
    array_plist = tmp_path / "com.local.array.plist"
    array_plist.write_bytes(plistlib.dumps(["not", "a", "dict"]))
    truncated_plist = tmp_path / "com.local.trunc.plist"
    truncated_plist.write_bytes(b"<?xml version='1.0'?><plist><dict>")

    assert read_plist_dict(bad_plist) is None
    assert read_plist_dict(array_plist) is None
    assert read_plist_dict(truncated_plist) is None
    assert read_plist_dict(tmp_path / "missing.plist") is None

    spec = ServiceSpec(label="org.example.good", program_arguments=["/usr/bin/true"], plist_dir=str(tmp_path))
    good_plist = tmp_path / "org.example.good.plist"
    good_plist.write_bytes(render_plist_bytes(spec))
    assert read_plist_dict(good_plist)["Label"] == "org.example.good"
    assert plist_matches_spec(good_plist, spec) is True
    assert plist_matches_spec(bad_plist, spec) is False
    assert plist_matches_spec(tmp_path / "missing.plist", spec) is False

    fake = FakeLaunchctl()
    adapter = LaunchdAdapter(tmp_path, runner=fake, uid=501, managed_labels=["org.example.good"])
    observed = {item.id: item for item in adapter.inspect()}
    assert observed["com.local.legacy"].managed is False
    assert observed["com.local.legacy"].desired_state is None
    assert observed["com.local.array"].desired_state is None
    assert observed["com.local.trunc"].desired_state is None
    assert observed["org.example.good"].managed is True


@pytest.mark.parametrize("probe", [lambda label, pid: 2, None])
def test_retire_label_defers_anchored_service_when_dependents_nonzero_or_unprobed(tmp_path: Path, probe) -> None:
    fake = FakeLaunchctl()
    legacy = _anchored_spec(tmp_path, "-m", "legacy").model_copy(update={"label": "com.local.legacy-web"})
    plist = tmp_path / f"{legacy.label}.plist"
    plist.write_bytes(render_plist_bytes(legacy))
    fake.jobs[f"gui/501/{legacy.label}"] = (888, legacy.program_arguments)

    adapter = LaunchdAdapter(
        tmp_path,
        runner=fake,
        uid=501,
        managed_labels=["org.example.web"],
        anchor_executables=[ANCHOR],
        dependents_probe=probe,
        sleep=lambda _: None,
    )
    assert adapter.retire_label(legacy.label, dry_run=True) is False
    assert adapter.retire_label(legacy.label, dry_run=False) is False
    assert legacy.label in adapter.deferred
    assert adapter.deferred[legacy.label].anchor_pid == 888
    assert adapter.deferred[legacy.label].dependents == (2 if probe else None)
    assert plist.exists()
    assert f"gui/501/{legacy.label}" in fake.jobs
    assert not any(call[1] == "bootout" for call in fake.calls)


def test_retire_label_boots_out_anchored_service_when_dependents_zero_or_once(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    legacy = _anchored_spec(tmp_path, "-m", "legacy").model_copy(update={"label": "com.local.legacy-web"})
    plist = tmp_path / f"{legacy.label}.plist"
    plist.write_bytes(render_plist_bytes(legacy))
    fake.jobs[f"gui/501/{legacy.label}"] = (888, legacy.program_arguments)

    once = ServiceSpec(
        label="com.local.legacy-once",
        program_arguments=[ANCHOR, "--once", "--", "/usr/bin/true"],
        plist_dir=str(tmp_path),
    )
    once_plist = tmp_path / f"{once.label}.plist"
    once_plist.write_bytes(render_plist_bytes(once))
    fake.jobs[f"gui/501/{once.label}"] = (889, once.program_arguments)

    adapter = LaunchdAdapter(
        tmp_path,
        runner=fake,
        uid=501,
        managed_labels=["org.example.web"],
        anchor_executables=[ANCHOR],
        dependents_probe=lambda label, pid: 0,
        sleep=lambda _: None,
    )
    assert adapter.retire_label(legacy.label, dry_run=True) is True
    assert plist.exists()
    assert adapter.retire_label(legacy.label, dry_run=False) is True
    assert legacy.label not in adapter.deferred
    assert not plist.exists()
    assert f"gui/501/{legacy.label}" not in fake.jobs

    # Anchored --once job is not long-lived, so even without a probe it retires cleanly.
    no_probe = LaunchdAdapter(
        tmp_path,
        runner=fake,
        uid=501,
        managed_labels=["org.example.web"],
        anchor_executables=[ANCHOR],
        dependents_probe=None,
        sleep=lambda _: None,
    )
    assert no_probe.retire_label(once.label, dry_run=False) is True
    assert not once_plist.exists()
    assert f"gui/501/{once.label}" not in fake.jobs


def test_default_dependents_probe_unblocks_anchored_update_and_retire_when_zero_dependents(
    tmp_path: Path, monkeypatch,
) -> None:
    """D-35: LaunchdAdapter and adapter_for_service default to a real dependents probe when anchored."""
    from types import SimpleNamespace
    from mpcore.launchd import adapter_for_service, deferred_retired_for

    fake = FakeLaunchctl()
    orig_call = fake.__call__

    def runner_with_ps(argv: Sequence[str]) -> ProcessResult:
        if argv[0] == "/bin/ps":
            # Only the anchor itself and its direct child exist -> 0 escaped dependents.
            return _result(argv, stdout=b" 777 1 anchor\n 778 777 python3\n")
        return orig_call(argv)

    monkeypatch.setattr(launchd, "responsible_pid", lambda pid: 777 if pid in (777, 778) else 1)

    old = _anchored_spec(tmp_path, "-m", "web", "--old")
    new = _anchored_spec(tmp_path, "-m", "web", "--new")
    (tmp_path / f"{old.label}.plist").write_bytes(render_plist_bytes(old))
    fake.jobs[f"gui/501/{old.label}"] = (777, old.program_arguments)

    # Omitting dependents_probe uses default_dependents_probe -> 0 outside dependents -> reloads cleanly.
    adapter = LaunchdAdapter(
        tmp_path,
        runner=runner_with_ps,
        uid=501,
        managed_labels=[new.label],
        anchor_executables=[ANCHOR],
        sleep=lambda _: None,
    )
    report = Reconciler().apply(adapter, [ResourceItem(id=new.label, desired_state=new)])
    assert report.verified and adapter.deferred == {}

    # adapter_for_service also wires a real probe when anchor_executables is non-empty (even if None passed).
    legacy = _anchored_spec(tmp_path, "-m", "legacy").model_copy(update={"label": "com.local.legacy-web"})
    (tmp_path / f"{legacy.label}.plist").write_bytes(render_plist_bytes(legacy))
    fake.jobs[f"gui/501/{legacy.label}"] = (777, legacy.program_arguments)
    profile = SimpleNamespace(
        state_dir=str(tmp_path),
        enabled_modules=["core"],
        service_modules={new.label: "core"},
        services=[new],
        host=SimpleNamespace(anchor=SimpleNamespace(executable=ANCHOR)),
    )
    svc_adapter, _ = adapter_for_service(profile, new.label, runner=runner_with_ps, plist_dir=tmp_path)
    svc_adapter._uid = 501
    assert svc_adapter.retire_label(legacy.label, dry_run=False) is True
    assert legacy.label not in svc_adapter.deferred

    # D-36: deferred_retired_for records a DeferredReload on the replacement when legacy is deferred.
    blocking_adapter = LaunchdAdapter(
        tmp_path,
        runner=fake,
        uid=501,
        managed_labels=[new.label],
        anchor_executables=[ANCHOR],
        dependents_probe=lambda _lbl, _pid: 2,
    )
    (tmp_path / f"{legacy.label}.plist").write_bytes(render_plist_bytes(legacy))
    fake.jobs[f"gui/501/{legacy.label}"] = (999, legacy.program_arguments)
    assert blocking_adapter.retire_label(legacy.label, dry_run=False) is False
    blocked = deferred_retired_for(blocking_adapter, new.label, [legacy.label])
    assert len(blocked) == 1 and blocked[0][0] == legacy.label
    assert new.label in blocking_adapter.deferred
    assert blocking_adapter.deferred[new.label].anchor_pid == 999
    assert blocking_adapter.deferred[new.label].dependents == 2

