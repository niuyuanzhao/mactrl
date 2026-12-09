"""Stale-executable detection on real processes and restart planning/verification with fakes."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from mpcore.launchd import LaunchdAdapter, ServiceSpec, render_plist_bytes

from mphost.phase import run_stale_phase
from mphost.restart_stale import StaleItem, plan_stale, restart_item, running_executable, stale_executable
from mphost.settings import AnchorAppSettings, HostSettings
from mphost_fakes import FakeLaunchctl, result

ANCHOR = "/Applications/Example Host.app/Contents/MacOS/example-host"


@pytest.mark.skipif(not shutil.which("cc") or not os.path.exists("/usr/sbin/lsof"), reason="needs cc and lsof")
def test_detects_deleted_and_replaced_executables_of_live_processes(tmp_path: Path) -> None:
    source = tmp_path / "nap.c"
    source.write_text("#include <unistd.h>\nint main(void){sleep(30);return 0;}\n")
    subprocess.run(["cc", "-o", str(tmp_path / "nap"), str(source)], check=True, timeout=60)
    gone, replaced, kept = (tmp_path / name for name in ("gone-nap", "replaced-nap", "kept-nap"))
    for path in (gone, replaced, kept):
        shutil.copy(tmp_path / "nap", path)
    procs = [subprocess.Popen([str(path)]) for path in (gone, replaced, kept)]
    try:
        deadline = time.monotonic() + 5
        while running_executable(procs[2].pid)[0] is None:
            assert time.monotonic() < deadline, "lsof never reported the fixture's executable"
            time.sleep(0.05)
        seen, _ = running_executable(procs[2].pid)
        assert seen is not None and os.path.samefile(seen, kept)
        gone.unlink()
        fresh = tmp_path / "new-nap"
        shutil.copy(tmp_path / "nap", fresh)
        os.replace(fresh, replaced)
        assert stale_executable(procs[0].pid) is not None
        assert stale_executable(procs[1].pid) is not None
        assert stale_executable(procs[2].pid) is None
    finally:
        for proc in procs:
            proc.kill()
            proc.wait(timeout=5)


def _spec(label: str, *args: str, **extra) -> ServiceSpec:
    return ServiceSpec(label=label, program_arguments=list(args), keep_alive=True, **extra)


SPECS = [
    _spec("org.example.web", ANCHOR, "--", "/py", "server.py"),
    _spec("org.example.oneshot", ANCHOR, "--once", "--", "/py", "job.py"),
    _spec("org.example.tmux", ANCHOR, "--", "/py", "-m", "tmux_server"),
    _spec("org.example.helper", "/rt/helper", "foreground"),
    _spec("org.example.fine", ANCHOR, "--", "/py", "fine.py"),
    _spec("org.example.daemon", "/usr/local/bin/daemon", domain="system"),
]
PIDS = {"org.example.web": 10, "org.example.oneshot": 20, "org.example.tmux": 30, "org.example.helper": 40,
        "org.example.fine": 50, "org.example.daemon": 60}
KIDS = {10: [11], 20: [21], 30: [31], 50: [51]}
COMMANDS = {11: "/old/python3 server.py", 21: "/old/python3 job.py", 31: "/opt/homebrew/bin/tmux -L x -D",
            40: "/rt/helper foreground", 51: "/py fine.py", 60: "/usr/local/bin/daemon"}
STALE = {11, 21, 31, 40, 60}


def test_plan_chooses_the_safe_restart_for_each_service() -> None:
    todo = plan_stale(SPECS, anchors={ANCHOR}, pid_of=lambda s: PIDS.get(s.label), children=lambda p: KIDS.get(p, []),
                      command=lambda p: COMMANDS.get(p, ""), stale=lambda p: f"/gone/{p}" if p in STALE else None)
    by_label = {item.label: item.action for item in todo}
    assert by_label == {"org.example.web": "sighup", "org.example.tmux": "manual",
                        "org.example.helper": "kickstart", "org.example.daemon": "privileged"}
    assert next(i for i in todo if i.label == "org.example.web").pid == 11


def _adapter(tmp_path: Path, fake: FakeLaunchctl, spec: ServiceSpec) -> LaunchdAdapter:
    (tmp_path / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec))
    return LaunchdAdapter(tmp_path, runner=fake, uid=501, anchor_executables=[ANCHOR])


def test_sighup_restart_succeeds_only_with_a_fresh_intact_child(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.web"] = 10
    adapter = _adapter(tmp_path, fake, SPECS[0])
    state = {"kids": [11]}
    fake.on_start = lambda target: state.update(kids=[12])
    item = StaleItem("org.example.web", 11, "/gone/11", "sighup")
    fresh = restart_item(item, adapter=adapter, children=lambda p: state["kids"], stale=lambda p: None,
                         wait=3, sleep=lambda s: None)
    assert fresh == 12
    assert ["/bin/launchctl", "kill", "SIGHUP", "gui/501/org.example.web"] in fake.calls
    assert not any("-k" in call for call in fake.calls)
    # Negative control: the same process still running after SIGHUP is a failure, not a restart.
    fake.on_start = lambda target: None
    now = [0.0]

    def tick(seconds: float) -> None:
        now[0] += seconds

    assert restart_item(item, adapter=adapter, children=lambda p: [11], stale=lambda p: None, wait=3,
                        sleep=tick, clock=lambda: now[0]) is None


def test_stale_phase_reports_restarts_failures_and_privileged_commands(tmp_path: Path) -> None:
    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.example.web"] = 10
    web = SPECS[0].model_copy(update={"plist_dir": str(tmp_path)})
    daemon = SPECS[5].model_copy(update={"plist_dir": str(tmp_path / "daemons")})
    (tmp_path / f"{web.label}.plist").write_bytes(render_plist_bytes(web))
    system_fake = FakeLaunchctl("system")
    system_fake.jobs["system/org.example.daemon"] = 60
    kids = {10: ["11"]}

    def runner(argv):
        if argv[0] == "/usr/bin/pgrep":
            return result(argv, stdout=("\n".join(kids.get(int(argv[2]), [])) + "\n").encode())
        if argv[0] == "/bin/ps":
            if "-xo" in argv:
                return result(argv, stdout=b"10 1 example-host\n11 10 python3\n60 1 daemon\n")
            return result(argv, stdout=COMMANDS.get(int(argv[-1]), "").encode())
        if argv[0] == "/usr/sbin/lsof":
            pid = int(argv[3])
            return result(argv, stdout=f"p{pid}\ni1\nn/gone/{pid}\n".encode() if pid in STALE else b"")
        raise AssertionError(argv)

    def adapter_for(spec: ServiceSpec) -> LaunchdAdapter:
        if spec.domain == "system":
            return LaunchdAdapter(tmp_path / "daemons", runner=system_fake, domain="system")
        return LaunchdAdapter(tmp_path, runner=fake, uid=501, anchor_executables=[ANCHOR], sleep=lambda s: None)

    settings = HostSettings(anchor=AnchorAppSettings(app_path="/Applications/Example Host.app",
                                                     executable_name="example-host"))
    settings = settings.model_copy(update={"stale": settings.stale.model_copy(update={"wait_seconds": 2})})
    checked = run_stale_phase(None, dry_run=True, settings=settings, services=[web, daemon], adapter_for=adapter_for,
                              runner=runner)
    assert checked.ok and any("needs restart: org.example.web" in n for n in checked.notes)
    assert checked.privileged_runbook == "/usr/bin/sudo /bin/launchctl kickstart -k system/org.example.daemon"
    assert not any(call[1] == "kill" for call in fake.calls)
    fake.on_start = lambda target: kids.update({10: ["12"]})
    done = run_stale_phase(None, dry_run=False, settings=settings, services=[web, daemon], adapter_for=adapter_for,
                           runner=runner)
    assert done.ok and "restarted org.example.web: pid 11 -> 12" in done.notes
    kids[10] = ["11"]
    fake.on_start = lambda target: None
    failed = run_stale_phase(None, dry_run=False, settings=settings, services=[web], adapter_for=adapter_for,
                             runner=runner)
    assert not failed.ok and "no fresh process replaced pid 11" in failed.failures[0]


def test_stale_phase_runs_report_patterns_once_across_groups_and_passes_runner(tmp_path: Path) -> None:
    web_a = SPECS[0].model_copy(update={"label": "org.example.web-a", "plist_dir": str(tmp_path / "dir-a")})
    web_b = SPECS[0].model_copy(update={"label": "org.example.web-b", "plist_dir": str(tmp_path / "dir-b")})
    daemon = SPECS[5].model_copy(update={"plist_dir": str(tmp_path / "daemons")})
    pgrep_patterns: list[str] = []
    launchctl_calls: list[list[str]] = []

    def runner(argv):
        if argv[0] == "/bin/launchctl":
            launchctl_calls.append(list(argv))
            return result(argv, stderr=b"Could not find service", rc=3)
        if argv[0] == "/usr/bin/pgrep" and argv[1] == "-f":
            pgrep_patterns.append(argv[2])
            return result(argv, stdout=b"999\n")
        if argv[0] == "/usr/sbin/lsof":
            return result(argv, stdout=b"p999\ni1\nn/gone/999\n")
        raise AssertionError(argv)

    settings = HostSettings(
        anchor=AnchorAppSettings(app_path="/Applications/Example Host.app", executable_name="example-host"),
    )
    settings = settings.model_copy(
        update={"stale": settings.stale.model_copy(update={"report_patterns": ["claude-session-supervisor"]})}
    )
    # adapter_for=None proves runner is forwarded into LaunchdAdapter(...) rather than hitting live launchctl.
    report = run_stale_phase(None, dry_run=True, settings=settings, services=[web_a, web_b, daemon], runner=runner)
    assert report.ok
    assert pgrep_patterns == ["claude-session-supervisor"]
    assert report.notes.count("1 processes matching 'claude-session-supervisor' run replaced files") == 1
    assert len(launchctl_calls) == 3


def test_stale_phase_discovers_and_restarts_plugin_managed_launchagents(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    agents_dir = home / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    plugin_spec = _spec("org.macos-platform.rime-rerank", "/old/python3", "-m", "rime_rerank")
    disabled_spec = _spec("org.macos-platform.disabled-svc", "/old/python3", "-m", "disabled")
    other_spec = _spec("com.unrelated.agent", "/old/python3", "-m", "other")
    for spec in (plugin_spec, disabled_spec, other_spec):
        (agents_dir / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec))
    # Symlinked plist should be skipped.
    outside_plist = tmp_path / "outside.plist"
    outside_plist.write_bytes(render_plist_bytes(_spec("org.macos-platform.symlinked", "/old/python3")))
    (agents_dir / "org.macos-platform.symlinked.plist").symlink_to(outside_plist)

    class Profile:
        state_dir = str(tmp_path / "state")
        enabled_modules: list[str] = []
        services = [disabled_spec]
        service_modules = {disabled_spec.label: "disabled-mod"}
        host = HostSettings(
            anchor=AnchorAppSettings(app_path="/Applications/Example Host.app", executable_name="example-host"),
        ).model_copy(update={"stale": HostSettings().stale.model_copy(update={"wait_seconds": 2})})

    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.macos-platform.rime-rerank"] = 700
    fake.jobs["gui/501/org.macos-platform.disabled-svc"] = 701
    fake.jobs["gui/501/com.unrelated.agent"] = 702
    fake.on_start = lambda target: fake.jobs.__setitem__(target, 705)

    def runner(argv):
        if argv[0] == "/bin/launchctl":
            return fake(argv)
        if argv[0] == "/usr/bin/pgrep":
            return result(argv, stdout=b"")
        if argv[0] == "/bin/ps":
            return result(argv, stdout=b"/old/python3 -m rime_rerank\n")
        if argv[0] == "/usr/sbin/lsof":
            pid = int(argv[3])
            return result(argv, stdout=f"p{pid}\ni1\nn/gone/{pid}\n".encode() if pid == 700 else b"")
        raise AssertionError(argv)

    report = run_stale_phase(
        Profile(),
        dry_run=False,
        adapter_for=lambda spec: LaunchdAdapter(
            Path(spec.plist_dir or agents_dir), runner=fake, uid=501, sleep=lambda s: None
        ),
        runner=runner,
    )
    assert report.ok and report.changed
    assert "restarted org.macos-platform.rime-rerank: pid 700 -> 705" in report.notes
    assert not any("disabled-svc" in " ".join(call) for call in fake.calls)
    assert not any("unrelated" in " ".join(call) for call in fake.calls)
    assert not any("symlinked" in " ".join(call) for call in fake.calls)


def test_plan_and_run_stale_defer_caller_workspace_and_mark_pre_execve_tmux_manual(tmp_path: Path) -> None:
    """D-10: pre-execve python3 -m mpclaude.tmux_server is manual, and caller ancestor workspace is deferred."""
    workspace_spec = _spec("org.macos-platform.workspace", ANCHOR, "--", "/py", "-m", "mpworkspace",
                           plist_dir=str(tmp_path))
    tmux_spec = _spec("org.macos-platform.tmux", ANCHOR, "--", "/py", "-m", "mpclaude.tmux_server",
                      plist_dir=str(tmp_path))
    other_spec = _spec("org.macos-platform.lanproxy", ANCHOR, "--", "/py", "-m", "lanproxy",
                       plist_dir=str(tmp_path))
    for spec in (workspace_spec, tmux_spec, other_spec):
        (tmp_path / f"{spec.label}.plist").write_bytes(render_plist_bytes(spec))

    fake = FakeLaunchctl()
    fake.jobs["gui/501/org.macos-platform.workspace"] = 100
    fake.jobs["gui/501/org.macos-platform.tmux"] = 200
    fake.jobs["gui/501/org.macos-platform.lanproxy"] = 300
    kids = {100: [101], 200: [201], 300: [301]}
    cmds = {
        101: "/old/python3 -m mpworkspace",
        201: "/old/python3 -m mpclaude.tmux_server --socket=claude",
        301: "/old/python3 -m lanproxy",
    }
    fake.on_start = lambda target: kids.update({300: [302]}) if "lanproxy" in target else None
    me = os.getpid()

    def runner(argv):
        if argv[0] == "/bin/launchctl":
            return fake(argv)
        if argv[0] == "/usr/bin/pgrep":
            return result(argv, stdout=("\n".join(str(p) for p in kids.get(int(argv[2]), [])) + "\n").encode())
        if argv[0] == "/bin/ps":
            if "-xo" in argv:
                # Current process descends from workspace child 101 -> anchor 100 -> 1.
                return result(argv, stdout=f"{me} 101 python3\n101 100 python3\n100 1 workspace-host\n".encode())
            return result(argv, stdout=cmds.get(int(argv[-1]), "").encode())
        if argv[0] == "/usr/sbin/lsof":
            pid = int(argv[3])
            return result(argv, stdout=f"p{pid}\ni1\nn/gone/{pid}\n".encode() if pid in (101, 201, 301) else b"")
        raise AssertionError(argv)

    settings = HostSettings(anchor=AnchorAppSettings(app_path="/Applications/Example Host.app",
                                                     executable_name="example-host"))
    settings = settings.model_copy(update={"stale": settings.stale.model_copy(update={"wait_seconds": 2})})
    report = run_stale_phase(
        None,
        dry_run=False,
        settings=settings,
        services=[workspace_spec, tmux_spec, other_spec],
        adapter_for=lambda spec: LaunchdAdapter(
            tmp_path, runner=fake, uid=501, anchor_executables=[ANCHOR], sleep=lambda s: None
        ),
        runner=runner,
    )
    assert report.ok
    assert any("deferred: would kill caller (org.macos-platform.workspace" in n for n in report.notes)
    assert any("org.macos-platform.tmux: tmux server pid 201" in n for n in report.notes)
    assert "restarted org.macos-platform.lanproxy: pid 301 -> 302" in report.notes
    signaled = [c[-1] for c in fake.calls if c[1] == "kill"]
    assert signaled == ["gui/501/org.macos-platform.lanproxy"]



