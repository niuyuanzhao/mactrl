"""Isolated tests and negative controls for process, reconcile, launchd, tmux, and http_guard."""

from __future__ import annotations

from collections.abc import Sequence
import errno
import json
import os
from pathlib import Path
import plistlib
import sys
import time
from typing import Any

from pydantic import BaseModel, ValidationError
import pytest

from mpcore.http_guard import (
    ConfigEndpointAdapter,
    EgressPolicy,
    IngressPolicy,
    check_fetch_metadata,
    check_safe_next_url,
    check_ws_origin,
    error_envelope,
    is_loopback_host_header,
    validate_egress_url,
)
from mpcore.launchd import LaunchdAdapter, ServiceSpec, render_plist_bytes
from mpcore.process import ManagedProcess, ProcessResult, executable_path, responsible_pid, run_argv
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem
from mpcore.resource import ResourceSpec, ResourceStore
from mpcore.tmux import TmuxClient, TmuxTarget


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        raise
    return True


def _wait_for_pid_exit(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_exists(pid):
            return True
        time.sleep(0.02)
    return not _pid_exists(pid)


def _ok_result(
    argv: Sequence[str], stdout: bytes = b"", stderr: bytes = b"", returncode: int | None = 0,
    *, timed_out: bool = False,
) -> ProcessResult:
    return ProcessResult(
        argv=list(argv),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        duration_ms=1.0,
    )


# ---------------------------------------------------------------------------
# mpcore.process
# ---------------------------------------------------------------------------


def test_run_argv_executes_and_passes_input() -> None:
    res = run_argv(
        [sys.executable, "-c", "import sys; data = sys.stdin.read(); sys.stdout.write(data.upper())"],
        input_bytes=b"hello core",
        timeout=5.0,
    )
    assert res.timed_out is False
    assert res.returncode == 0
    assert res.stdout == b"HELLO CORE"
    assert res.stderr == b""
    assert res.duration_ms >= 0.0


def test_responsible_pid_and_executable_path_answer_for_current_process() -> None:
    pid = os.getpid()
    assert isinstance(responsible_pid(pid), int)
    actual = executable_path(pid)
    framework_bin = Path(os.path.realpath(sys.base_prefix)) / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    expected = {os.path.realpath(sys.executable)}
    if framework_bin.is_file():
        expected.add(os.path.realpath(framework_bin))
    assert actual in expected
    assert executable_path(-1) is None


def test_run_argv_passes_only_explicit_lock_fds(tmp_path: Path) -> None:
    from mpcore.fs import file_lock

    lock = tmp_path / "child.lock"
    probe = (
        "import fcntl, os, sys\n"
        "fd, path = int(sys.argv[1]), sys.argv[2]\n"
        "try:\n    os.fstat(fd)\nexcept OSError:\n    print('closed'); raise SystemExit\n"
        "other = os.open(path, os.O_RDONLY)\n"
        "try:\n    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)\n    print('free')\n"
        "except BlockingIOError:\n    print('held-by-inherited-fd')\n"
    )
    with file_lock(lock) as fd:
        argv = [sys.executable, "-c", probe, str(fd), str(lock)]
        assert run_argv(argv, timeout=5.0).stdout == b"closed\n"
        assert run_argv(argv, timeout=5.0, pass_fds=(fd,)).stdout == b"held-by-inherited-fd\n"
    with file_lock(lock, blocking=False):
        pass  # Child copies are closed; the lock is released.


def test_run_argv_rejects_invalid_argv() -> None:
    with pytest.raises(TypeError):
        run_argv("echo hi")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_argv([])
    with pytest.raises(ValueError):
        run_argv(["", "arg"])
    with pytest.raises(ValueError):
        run_argv(["/bin/echo", "bad\x00arg"])


def test_run_argv_allows_empty_string_in_non_executable_args() -> None:
    res = run_argv(
        [sys.executable, "-c", "import sys; sys.stdout.write(repr(sys.argv[1:]))", "", "after"],
        timeout=5.0,
    )
    assert res.timed_out is False
    assert res.returncode == 0
    assert res.stdout == b"['', 'after']"


def test_run_argv_caps_huge_stdout_and_stderr() -> None:
    code = "import sys; sys.stdout.buffer.write(b'A' * 200000); sys.stderr.buffer.write(b'B' * 200000)"
    res = run_argv([sys.executable, "-c", code], max_output_bytes=4096, timeout=5.0)
    assert res.timed_out is False
    assert res.returncode == 0
    assert len(res.stdout) == 4096
    assert res.stdout == b"A" * 4096
    assert len(res.stderr) == 4096
    assert res.stderr == b"B" * 4096


def test_run_argv_timeout_kills_spawned_child_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    launcher = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    grandchild_pid: int | None = None
    try:
        res = run_argv([sys.executable, "-c", launcher], timeout=0.4)
        assert res.timed_out is True
        assert res.returncode is None
        assert pid_file.exists(), "grandchild failed to record its PID before timeout"
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _wait_for_pid_exit(grandchild_pid, timeout=2.0), f"grandchild PID {grandchild_pid} leaked"
    finally:
        if grandchild_pid is not None and _pid_exists(grandchild_pid):
            os.kill(grandchild_pid, 9)


def test_run_argv_timeout_kills_grandchild_holding_pipe_after_leader_exits(tmp_path: Path) -> None:
    pid_file = tmp_path / "orphan_pipe_holder.pid"
    launcher = (
        "import pathlib, subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "sys.exit(0)"
    )
    grandchild_pid: int | None = None
    try:
        res = run_argv([sys.executable, "-c", launcher], timeout=0.4)
        assert res.timed_out is True
        assert res.returncode is None
        assert pid_file.exists(), "grandchild failed to record its PID before leader exited"
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _wait_for_pid_exit(grandchild_pid, timeout=2.0), (
            f"grandchild PID {grandchild_pid} holding stdout/stderr survived timeout after leader exited"
        )
    finally:
        if grandchild_pid is None and pid_file.exists():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                grandchild_pid = int(raw)
        if grandchild_pid is not None and _pid_exists(grandchild_pid):
            os.kill(grandchild_pid, 9)


def test_managed_process_tracks_pgid_and_terminates_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "managed_child.pid"
    launcher = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    proc = ManagedProcess([sys.executable, "-c", launcher])
    grandchild_pid: int | None = None
    try:
        leader_pid = proc.start()
        assert proc.pid == leader_pid
        assert proc.pgid == leader_pid
        assert proc.is_running() is True
        with pytest.raises(RuntimeError):
            proc.start()

        deadline = time.monotonic() + 2.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert _pid_exists(grandchild_pid)

        code = proc.terminate_group(grace_seconds=0.3)
        assert code is not None
        assert proc.is_running() is False
        assert _wait_for_pid_exit(grandchild_pid, timeout=2.0)
        assert proc.terminate_group(grace_seconds=0.1) == code
    finally:
        proc.terminate_group(grace_seconds=0.2)
        if grandchild_pid is not None and _pid_exists(grandchild_pid):
            os.kill(grandchild_pid, 9)


# ---------------------------------------------------------------------------
# mpcore.reconcile
# ---------------------------------------------------------------------------


class _FakeAdapter:
    name = "fake"

    def __init__(self, initial: dict[str, ResourceItem], *, verify_result: bool = True) -> None:
        self.state: dict[str, ResourceItem] = dict(initial)
        self.apply_calls: list[PlanAction] = []
        self.verify_calls: int = 0
        self.verify_result = verify_result

    def inspect(self) -> list[ResourceItem]:
        return list(self.state.values())

    def apply_action(self, action: PlanAction) -> None:
        self.apply_calls.append(action)
        if action.op in ("add", "update"):
            self.state[action.id] = ResourceItem(id=action.id, desired_state=action.payload, managed=True)
        elif action.op == "remove":
            self.state.pop(action.id, None)

    def verify(self, desired: Sequence[ResourceItem]) -> bool:
        self.verify_calls += 1
        return self.verify_result


def test_reconciler_plan_is_strictly_read_only() -> None:
    adapter = _FakeAdapter({"existing": ResourceItem(id="existing", desired_state={"v": 1}, managed=True)})
    desired = [
        ResourceItem(id="existing", desired_state={"v": 2}, managed=True),
        ResourceItem(id="added", desired_state={"v": 1}, managed=True),
    ]
    plan = Reconciler().plan(adapter, desired, allow_prune=False)
    assert adapter.apply_calls == []
    assert adapter.verify_calls == 0
    assert plan.has_changes is True
    assert [(a.op, a.id) for a in plan.actions] == [("update", "existing"), ("add", "added")]


def test_reconciler_prune_boundaries_and_dry_run() -> None:
    adapter = _FakeAdapter(
        {
            "keep": ResourceItem(id="keep", desired_state="ok", managed=True),
            "extra_managed": ResourceItem(id="extra_managed", desired_state="old", managed=True),
            "extra_unmanaged": ResourceItem(id="extra_unmanaged", desired_state="user", managed=False),
        }
    )
    desired = [ResourceItem(id="keep", desired_state="ok", managed=True)]
    reconciler = Reconciler()

    no_prune = reconciler.apply(adapter, desired, allow_prune=False)
    assert no_prune.applied == []
    assert no_prune.verified is True
    assert "extra_managed" in adapter.state
    assert "extra_unmanaged" in adapter.state

    plan_no_prune = reconciler.plan(adapter, desired, allow_prune=False)
    assert plan_no_prune.pruned_skipped == ["extra_managed", "extra_unmanaged"]

    dry = reconciler.apply(adapter, desired, dry_run=True, allow_prune=True)
    assert dry.dry_run is True
    assert dry.applied == []
    assert dry.verified is False
    assert adapter.apply_calls == []

    pruned = reconciler.apply(adapter, desired, allow_prune=True)
    assert [(a.op, a.id) for a in pruned.applied] == [("remove", "extra_managed")]
    assert "extra_managed" not in adapter.state
    assert "extra_unmanaged" in adapter.state


def test_reconciler_surfaces_verify_failure() -> None:
    adapter = _FakeAdapter({}, verify_result=False)
    desired = [ResourceItem(id="svc", desired_state={"port": 8080}, managed=True)]
    report = Reconciler().apply(adapter, desired)
    assert len(report.applied) == 1
    assert report.verified is False
    assert report.errors


# ---------------------------------------------------------------------------
# mpcore.launchd
# ---------------------------------------------------------------------------


def test_render_plist_bytes_round_trips_through_plistlib() -> None:
    spec = ServiceSpec(
        label="org.example.worker",
        program_arguments=["/opt/homebrew/bin/python3", "-m", "worker"],
        working_directory="/tmp/work",
        environment_variables={"LOG_LEVEL": "info"},
        run_at_load=True,
        keep_alive={"SuccessfulExit": False},
        start_interval=60,
        stdout_path="/tmp/out.log",
        stderr_path="/tmp/err.log",
    )
    raw = render_plist_bytes(spec)
    parsed = plistlib.loads(raw)
    assert parsed["Label"] == "org.example.worker"
    assert parsed["ProgramArguments"] == ["/opt/homebrew/bin/python3", "-m", "worker"]
    assert parsed["WorkingDirectory"] == "/tmp/work"
    assert parsed["EnvironmentVariables"] == {"LOG_LEVEL": "info"}
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["StartInterval"] == 60
    assert parsed["StandardOutPath"] == "/tmp/out.log"
    assert parsed["StandardErrorPath"] == "/tmp/err.log"
    assert "WatchPaths" not in parsed
    assert "ProcessType" not in parsed


def test_service_spec_watch_paths_and_process_type_roundtrip_and_validation(tmp_path: Path) -> None:
    from mpcore.launchd import _plist_dict_to_spec

    spec = ServiceSpec(
        label="org.example.watcher",
        program_arguments=["/usr/bin/true"],
        run_at_load=False,
        keep_alive=False,
        watch_paths=["/tmp/config.yaml", "/tmp/other.conf"],
        process_type="Background",
        plist_dir=str(tmp_path),
    )
    raw = render_plist_bytes(spec)
    parsed = plistlib.loads(raw)
    assert parsed["WatchPaths"] == ["/tmp/config.yaml", "/tmp/other.conf"]
    assert parsed["ProcessType"] == "Background"
    assert _plist_dict_to_spec(parsed, tmp_path) == spec

    # Unknown ProcessType in an existing plist on disk is treated as None rather than crashing.
    parsed_unknown_pt = dict(parsed, ProcessType="UnknownType")
    roundtripped_unknown = _plist_dict_to_spec(parsed_unknown_pt, tmp_path)
    assert roundtripped_unknown is not None
    assert roundtripped_unknown.process_type is None

    # Invalid ProcessType, empty/NUL/duplicate watch_paths are rejected by ServiceSpec.
    with pytest.raises(ValidationError):
        ServiceSpec(label="org.example.badpt", program_arguments=["/usr/bin/true"], process_type="Realtime")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ServiceSpec(label="org.example.badwp1", program_arguments=["/usr/bin/true"], watch_paths=[""])
    with pytest.raises(ValidationError):
        ServiceSpec(label="org.example.badwp2", program_arguments=["/usr/bin/true"], watch_paths=["/tmp/bad\x00path"])
    with pytest.raises(ValidationError):
        ServiceSpec(
            label="org.example.badwp3",
            program_arguments=["/usr/bin/true"],
            watch_paths=["/tmp/same", "/tmp/same"],
        )


@pytest.mark.parametrize(
    "spec_kwargs",
    [
        {"start_interval": 240, "keep_alive": False, "run_at_load": True},
        {"watch_paths": ["/tmp/x"], "keep_alive": False, "run_at_load": False, "process_type": "Background"},
    ],
)
def test_launchd_adapter_triggered_oneshot_accepts_waiting_and_rejects_unloaded(
    tmp_path: Path, spec_kwargs: dict[str, Any]
) -> None:
    domain = "gui/501"
    label = "org.example.triggered"
    loaded_state: dict[str, bytes] = {}
    calls: list[list[str]] = []

    def fake_launchctl(argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        calls.append(cmd)
        sub = cmd[1]
        if sub == "print":
            out = loaded_state.get(cmd[2])
            if out is None:
                return _ok_result(cmd, stderr=b"Could not find service", returncode=3)
            return _ok_result(cmd, stdout=out)
        if sub == "bootstrap":
            parsed = plistlib.loads(Path(cmd[3]).read_bytes())
            loaded_state[f"{cmd[2]}/{parsed['Label']}"] = b"state = waiting\n"
            return _ok_result(cmd)
        if sub == "bootout":
            loaded_state.pop(cmd[2], None)
            return _ok_result(cmd)
        if sub == "kickstart":
            raise AssertionError(f"triggered oneshot should not force kickstart when loaded: {cmd}")
        raise AssertionError(f"unexpected launchctl subcommand: {cmd}")

    adapter = LaunchdAdapter(tmp_path, runner=fake_launchctl, uid=501, managed_labels=[label])
    spec = ServiceSpec(label=label, program_arguments=["/usr/bin/true"], plist_dir=str(tmp_path), **spec_kwargs)
    desired = [ResourceItem(id=label, desired_state=spec, managed=True)]

    # Negative control: plist exists on disk, but service is NOT loaded in launchd -> inspect drifts & verify fails.
    (tmp_path / f"{label}.plist").write_bytes(render_plist_bytes(spec))
    inspected_unloaded = adapter.inspect()
    assert len(inspected_unloaded) == 1
    assert inspected_unloaded[0].desired_state is None
    assert adapter.verify(desired) is False

    # Reconciler bootstraps the job; once launchd reports state = waiting (no PID), it must converge without kickstart.
    report = Reconciler().apply(adapter, desired)
    assert report.verified is True
    assert [(a.op, a.id) for a in report.applied] == [("update", label)]
    assert any(c[1] == "bootstrap" for c in calls)
    assert not any(c[1] == "kickstart" for c in calls)
    assert adapter.inspect()[0].desired_state == spec
    assert adapter.verify(desired) is True

    # Negative control: unloading the job again must fail inspect and verify.
    loaded_state.pop(f"{domain}/{label}", None)
    assert adapter.inspect()[0].desired_state is None
    assert adapter.verify(desired) is False


def test_launchd_adapter_distinguishes_loaded_only_vs_running_pid(tmp_path: Path) -> None:
    domain = "gui/501"
    label = "org.example.agent"
    loaded_state: dict[str, dict[str, Any]] = {}
    calls: list[list[str]] = []

    def fake_launchctl(argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        calls.append(cmd)
        sub = cmd[1]
        if sub == "print":
            target = cmd[2]
            info = loaded_state.get(target)
            if info is None:
                return _ok_result(cmd, stderr=b"Could not find service", returncode=3)
            if info.get("pid") is None:
                return _ok_result(cmd, stdout=b"state = waiting\n")
            return _ok_result(cmd, stdout=f"state = running\npid = {info['pid']}\n".encode("utf-8"))
        if sub == "bootstrap":
            plist_path = Path(cmd[3])
            parsed = plistlib.loads(plist_path.read_bytes())
            loaded_state[f"{cmd[2]}/{parsed['Label']}"] = {"pid": None}
            return _ok_result(cmd)
        if sub == "kickstart":
            target = cmd[3]
            loaded_state[target] = {"pid": 4242}
            return _ok_result(cmd)
        if sub == "bootout":
            loaded_state.pop(cmd[2], None)
            return _ok_result(cmd)
        raise AssertionError(f"unexpected launchctl subcommand: {cmd}")

    adapter = LaunchdAdapter(tmp_path, runner=fake_launchctl, uid=501, managed_labels=[label])
    spec = ServiceSpec(
        label=label,
        program_arguments=["/usr/bin/true"],
        plist_dir=str(tmp_path),
    )
    desired = [ResourceItem(id=label, desired_state=spec, managed=True)]

    # Negative control: plist exists and launchd reports loaded-only (waiting, no PID).
    plist_file = tmp_path / f"{label}.plist"
    plist_file.write_bytes(render_plist_bytes(spec))
    loaded_state[f"{domain}/{label}"] = {"pid": None}

    inspected = adapter.inspect()
    assert len(inspected) == 1
    assert inspected[0].desired_state is None
    assert adapter.verify(desired) is False

    # Reconciler should update/bootstrap/kickstart until running PID is observed.
    report = Reconciler().apply(adapter, desired)
    assert report.verified is True
    assert [(a.op, a.id) for a in report.applied] == [("update", label)]
    assert any(c[1] == "kickstart" and c[3] == f"{domain}/{label}" for c in calls)
    assert adapter.inspect()[0].desired_state == spec

    # Negative control: if process exits while plist stays on disk, verify must fail.
    loaded_state[f"{domain}/{label}"] = {"pid": None}
    assert adapter.verify(desired) is False


@pytest.mark.parametrize("rc,stderr,timed_out,detail", [
    (None, b"Could not find service", True, "timed out"),
    (1, b"Permission denied", False, "Permission denied"),
    (1, b"", False, "exit 1"),
    (3, b"Could not find domain", False, "Could not find domain"),
])
@pytest.mark.parametrize("existing_plist", [True, False])
def test_launchd_observation_failure_aborts_before_writes(tmp_path, rc, stderr, timed_out, detail, existing_plist):
    label = "org.example.agent"
    target = ["/bin/launchctl", "print", f"gui/501/{label}"]
    calls = []

    def fake_launchctl(argv):
        calls.append(list(argv))
        assert list(argv) == target
        return _ok_result(argv, stderr=stderr, returncode=rc, timed_out=timed_out)

    plists = tmp_path / "agents"
    plist = plists / f"{label}.plist"
    spec = ServiceSpec(label=label, program_arguments=["/usr/bin/true"], plist_dir=str(plists))
    before = render_plist_bytes(spec)
    if existing_plist:
        plists.mkdir()
        plist.write_bytes(before)
        snapshot = plist.stat()
    adapter = LaunchdAdapter(plists, runner=fake_launchctl, uid=501, managed_labels=[label])
    desired = [ResourceItem(id=label, desired_state=spec)]
    reconciler = Reconciler()
    for operation in (adapter.inspect, lambda: reconciler.apply(adapter, desired)):
        with pytest.raises(RuntimeError, match=f"launchctl print failed.*{detail}"):
            operation()
    assert calls == [target, target]
    if existing_plist:
        assert list(plists.iterdir()) == [plist]
        assert plist.read_bytes() == before
        assert (plist.stat().st_ino, plist.stat().st_mtime_ns) == (snapshot.st_ino, snapshot.st_mtime_ns)
    else:
        assert not plists.exists()


def test_service_spec_rejects_unknown_fields_such_as_typoed_run_at_load() -> None:
    with pytest.raises(ValidationError):
        ServiceSpec.model_validate({
            "label": "org.example.typo",
            "program_arguments": ["/usr/bin/true"],
            "runAtLoad": False,
        })


def test_launchd_inspect_surfaces_loaded_label_without_plist_and_plans_update(tmp_path: Path) -> None:
    domain = "gui/501"
    label = "org.example.orphan"
    spec = ServiceSpec(label=label, program_arguments=["/usr/bin/true"], plist_dir=str(tmp_path))
    loaded = {f"{domain}/{label}": (0, b"state = running\npid = 777\n", b"")}

    def fake_launchctl(argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        if cmd[1] != "print":
            raise AssertionError(f"unexpected launchctl subcommand: {cmd}")
        rc, out, err = loaded.get(cmd[2], (3, b"", b"Could not find service"))
        return _ok_result(cmd, stdout=out, stderr=err, returncode=rc)

    adapter = LaunchdAdapter(tmp_path, runner=fake_launchctl, uid=501, managed_labels=[label])
    observed = adapter.inspect()
    assert [(item.id, item.managed, item.desired_state) for item in observed] == [(label, True, None)]
    plan = Reconciler().plan(adapter, [ResourceItem(id=label, desired_state=spec, managed=True)])
    assert [(action.op, action.id) for action in plan.actions] == [("update", label)]


def test_launchd_adapter_bootout_failure_preserves_plist_and_stopped_pid_fails_verify(tmp_path: Path) -> None:
    domain = "gui/501"
    active_label = "org.example.active"
    retiring_label = "org.example.retiring"
    bootout_rc = 5
    bootout_stderr = b"Input/output error"
    service_print: dict[str, tuple[int, bytes, bytes]] = {
        f"{domain}/{active_label}": (0, b"state = not running\npid = 9191\n", b""),
        f"{domain}/{retiring_label}": (0, b"state = running\npid = 5151\n", b""),
    }

    def fake_launchctl(argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        sub = cmd[1]
        if sub == "print":
            rc, out, err = service_print.get(cmd[2], (3, b"", b"Could not find service"))
            return _ok_result(cmd, stdout=out, stderr=err, returncode=rc)
        if sub == "bootout":
            if bootout_rc == 0:
                service_print.pop(cmd[2], None)
            return _ok_result(cmd, stderr=bootout_stderr, returncode=bootout_rc)
        raise AssertionError(f"unexpected launchctl subcommand: {cmd}")

    active_spec = ServiceSpec(label=active_label, program_arguments=["/usr/bin/true"], plist_dir=str(tmp_path))
    retiring_spec = ServiceSpec(label=retiring_label, program_arguments=["/usr/bin/true"], plist_dir=str(tmp_path))
    active_plist = tmp_path / f"{active_label}.plist"
    retiring_plist = tmp_path / f"{retiring_label}.plist"
    active_plist.write_bytes(render_plist_bytes(active_spec))
    retiring_plist.write_bytes(render_plist_bytes(retiring_spec))

    adapter = LaunchdAdapter(
        tmp_path,
        runner=fake_launchctl,
        uid=501,
        managed_labels=[active_label, retiring_label],
    )

    # Negative control: state = not running with a stale PID must NOT pass verify().
    assert adapter.verify([ResourceItem(id=active_label, desired_state=active_spec, managed=True)]) is False
    # Negative control: missing state line with PID alone must NOT pass verify().
    service_print[f"{domain}/{active_label}"] = (0, b"pid = 9191\n", b"")
    assert adapter.verify([ResourceItem(id=active_label, desired_state=active_spec, managed=True)]) is False

    # Mark active service as genuinely running so reconciler focuses on pruning retiring_label.
    service_print[f"{domain}/{active_label}"] = (0, b"state = running\npid = 9191\n", b"")
    desired = [ResourceItem(id=active_label, desired_state=active_spec, managed=True)]

    # Negative control: non-"not-found" bootout failure must fail apply and preserve the plist on disk.
    report_fail = Reconciler().apply(adapter, desired, allow_prune=True)
    assert report_fail.verified is False
    assert report_fail.errors
    assert retiring_plist.exists(), "plist was unlinked despite launchctl bootout failure"

    # When bootout reports "not loaded" (rc=3), prune unlinks plist; if still loaded, verify must fail.
    bootout_rc = 3
    bootout_stderr = b"Could not find service"
    report_still_loaded = Reconciler().apply(adapter, desired, allow_prune=True)
    assert not retiring_plist.exists()
    assert report_still_loaded.verified is False

    # Once launchctl print also confirms the pruned service is unloaded, verify succeeds.
    service_print.pop(f"{domain}/{retiring_label}", None)
    assert adapter.verify(desired) is True


_EIO = (5, b"Bootstrap failed: 5: Input/output error")


class _ScriptedLaunchd:
    """Fake launchctl with an injected clock and sleep that share one ordered event log.

    bootout returns at once but the label keeps answering launchctl print for
    `linger_polls` more polls (None: it never leaves), modelling the asynchronous
    unload that makes an immediate re-bootstrap fail with EIO on a real host.
    """

    label = "org.example.racy"
    target = f"gui/501/{label}"

    def __init__(
        self,
        *,
        loaded: bool = True,
        linger_polls: int | None = 0,
        bootstrap_results: Sequence[tuple[int | None, bytes]] = (),
        bootstrap_timeout: bool = False,
    ) -> None:
        self.state = "running" if loaded else "absent"
        self.linger_polls = linger_polls
        self.bootstrap_results = list(bootstrap_results)
        self.bootstrap_timeout = bootstrap_timeout
        self.events: list[str] = []
        self.now = 0.0
        self.slept = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.events.append("sleep")
        self.now += seconds
        self.slept += seconds
        assert self.slept < 60.0, "launchd wait loop ignored its deadline"

    def __call__(self, argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        sub = cmd[1]
        self.events.append(sub)
        if sub == "print":
            assert cmd[2] == self.target
            if self.state == "unloading":
                if self.linger_polls is not None and self.linger_polls <= 0:
                    self.state = "absent"
                elif self.linger_polls is not None:
                    self.linger_polls -= 1
            if self.state == "absent":
                return _ok_result(cmd, stderr=b"Could not find service", returncode=3)
            return _ok_result(cmd, stdout=b"state = running\npid = 4242\n")
        if sub == "bootout":
            assert cmd[2] == self.target
            self.state = "unloading"
            return _ok_result(cmd)
        if sub == "bootstrap":
            assert self.state == "absent", "bootstrap issued while the label was still in the domain"
            if self.bootstrap_timeout:
                return _ok_result(cmd, returncode=None, timed_out=True)
            rc, err = self.bootstrap_results.pop(0) if self.bootstrap_results else (0, b"")
            if rc == 0:
                self.state = "running"
            return _ok_result(cmd, stderr=err, returncode=rc)
        raise AssertionError(f"unexpected launchctl subcommand: {cmd}")

    def adapter(self, plist_dir: Path) -> LaunchdAdapter:
        return LaunchdAdapter(
            plist_dir, runner=self, uid=501, managed_labels=[self.label], sleep=self.sleep, clock=self.clock
        )

    def action(self, op: str, plist_dir: Path) -> PlanAction:
        spec = ServiceSpec(label=self.label, program_arguments=["/usr/bin/true"], plist_dir=str(plist_dir))
        return PlanAction(op=op, id=self.label, reason="test", payload=None if op == "remove" else spec)


@pytest.mark.parametrize("op", ["update", "remove"])
def test_launchd_waits_for_lingering_label_to_leave_domain_after_bootout(tmp_path: Path, op: str) -> None:
    fake = _ScriptedLaunchd(linger_polls=3)
    plist = tmp_path / f"{fake.label}.plist"
    plist.write_bytes(b"stale")
    fake.adapter(tmp_path).apply_action(fake.action(op, tmp_path))

    unload = ["bootout", "print", "sleep", "print", "sleep", "print", "sleep", "print"]
    # Negative control: without the wait, bootstrap would follow bootout directly and the fake would assert.
    assert fake.events == (unload + ["bootstrap", "print"] if op == "update" else unload)
    assert plist.exists() is (op == "update")


@pytest.mark.parametrize("op", ["update", "remove"])
def test_launchd_label_that_never_leaves_domain_raises_without_bootstrap(tmp_path: Path, op: str) -> None:
    fake = _ScriptedLaunchd(linger_polls=None)
    adapter = fake.adapter(tmp_path)
    with pytest.raises(RuntimeError, match=rf"gui/501/{fake.label} is still loaded 10s after bootout"):
        adapter.apply_action(fake.action(op, tmp_path))

    assert "bootstrap" not in fake.events
    assert fake.events[0] == "bootout"
    assert 10.0 <= fake.slept <= 10.0 + 0.25 + 1e-9
    assert fake.events.count("print") == fake.events.count("sleep") + 1
    if op == "remove":
        # The plist is gone but the pruned label is still loaded, so convergence must not be reported.
        assert not (tmp_path / f"{fake.label}.plist").exists()
        assert adapter.verify([]) is False


@pytest.mark.parametrize("transient", [_EIO, (5, b""), (1, b"Bootstrap failed: 5: Input/output error")])
def test_launchd_bootstrap_retries_transient_eio_then_succeeds(
    tmp_path: Path, transient: tuple[int, bytes]
) -> None:
    fake = _ScriptedLaunchd(loaded=False, bootstrap_results=[transient, transient])
    fake.adapter(tmp_path).apply_action(fake.action("add", tmp_path))

    assert fake.events == ["bootstrap", "sleep", "bootstrap", "sleep", "bootstrap", "print"]
    assert fake.state == "running"


def test_launchd_bootstrap_gives_up_after_eight_transient_failures(tmp_path: Path) -> None:
    fake = _ScriptedLaunchd(linger_polls=0, bootstrap_results=[_EIO] * 8)
    with pytest.raises(RuntimeError, match=r"bootstrap failed for org\.example\.racy after 8 attempts: .*Input/output"):
        fake.adapter(tmp_path).apply_action(fake.action("update", tmp_path))

    assert fake.events[:2] == ["bootout", "print"]
    assert fake.events.count("bootstrap") == 8
    assert fake.events[2:] == ["bootstrap", "sleep"] * 7 + ["bootstrap"]
    assert fake.state == "absent"


@pytest.mark.parametrize("failure,detail", [
    ({"bootstrap_results": [(1, b"Bootstrap failed: 1: Operation not permitted")]}, "Bootstrap failed: 1: Operation not permitted"),
    ({"bootstrap_results": [(37, b"")]}, "exit 37"),
    ({"bootstrap_timeout": True}, "timed out"),
])
def test_launchd_bootstrap_non_transient_failure_is_not_retried(
    tmp_path: Path, failure: dict[str, Any], detail: str
) -> None:
    fake = _ScriptedLaunchd(loaded=False, **failure)
    with pytest.raises(RuntimeError, match=rf"launchctl bootstrap failed for org\.example\.racy: {detail}"):
        fake.adapter(tmp_path).apply_action(fake.action("add", tmp_path))

    assert fake.events == ["bootstrap"]


def test_launchd_adapter_rejects_non_positive_unload_timeout(tmp_path: Path) -> None:
    for bad in (0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="unload_timeout"):
            LaunchdAdapter(tmp_path, runner=_ok_result, uid=501, unload_timeout=bad)


# ---------------------------------------------------------------------------
# mpcore.tmux
# ---------------------------------------------------------------------------


def test_tmux_client_argv_socket_client_target_and_session_colon() -> None:
    recorded: list[list[str]] = []

    def fake_runner(argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        recorded.append(cmd)
        return _ok_result(cmd, stdout=b"ok\n")

    target = TmuxTarget(
        socket="work-sock",
        session="proj.1",
        window="@2",
        pane="%9",
        client="/dev/ttys003",
    )
    client = TmuxClient(target, runner=fake_runner, tmux_bin="/opt/homebrew/bin/tmux")

    client.list_windows(fmt="#{window_id}")
    client.list_panes(fmt="#{pane_id}")
    client.set_option("@role", "main", scope="session")
    client.get_option("@role", scope="session")
    client.set_option("@pane_tag", "end;", scope="pane")
    client.send_keys("echo hi;", literal=True)
    client.display_message("#{client_width}:#{pane_id}")

    assert recorded == [
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "list-windows", "-t", "proj.1:", "-F", "#{window_id}"],
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "list-panes", "-t", "@2", "-F", "#{pane_id}"],
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "set-option", "-t", "proj.1:", "@role", "main"],
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "show-option", "-v", "-t", "proj.1:", "@role"],
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "set-option", "-p", "-t", "%9", "@pane_tag", "end\\;"],
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "send-keys", "-t", "%9", "-l", "--", "echo hi\\;"],
        [
            "/opt/homebrew/bin/tmux",
            "-L",
            "work-sock",
            "display-message",
            "-p",
            "-c",
            "/dev/ttys003",
            "-t",
            "%9",
            "--",
            "#{client_width}:#{pane_id}",
        ],
    ]

    # Session with existing trailing colon must not double-colon when composing window/pane refs.
    composed_calls: list[list[str]] = []
    composed_client = TmuxClient(
        TmuxTarget(socket="work-sock", session="proj:", window="2", pane="1"),
        runner=lambda argv: (composed_calls.append(list(argv)), _ok_result(argv))[1],
        tmux_bin="/opt/homebrew/bin/tmux",
    )
    composed_client.set_option("@cleared", "", scope="pane")
    composed_client.list_panes()
    assert composed_calls == [
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "set-option", "-p", "-t", "proj:2.1", "@cleared", ""],
        ["/opt/homebrew/bin/tmux", "-L", "work-sock", "list-panes", "-t", "proj:2"],
    ]


def test_tmux_client_requires_scope_fields() -> None:
    client = TmuxClient(TmuxTarget(socket="isolated"), runner=_ok_result)
    with pytest.raises(ValueError):
        client.set_option("@opt", "1", scope="session")
    with pytest.raises(ValueError):
        client.set_option("@opt", "1", scope="window")
    with pytest.raises(ValueError):
        client.send_keys("Enter")


# ---------------------------------------------------------------------------
# mpcore.http_guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:1", "LOCALHOST:65535", "[::1]", "[::1]:8080", " localhost\t"])
def test_loopback_host_header_accepts_local_authorities(host: str) -> None:
    assert is_loopback_host_header(host)


@pytest.mark.parametrize("host", [
    None, "", " \t", "::1", "[::1", "[::1]]", "[[::1]]", "[localhost]", "[127.0.0.1]",
    "[::1]extra", "[::1]:", "localhost:0", "localhost:65536", "localhost:+80", "localhost:８０",
    "localhost:8 0", "localhost\r\n", "localhost\x00", "localhost.example.invalid", "[::2]:80", "192.0.2.1:80",
])
def test_loopback_host_header_rejects_invalid_or_nonlocal_authorities(host: str | None) -> None:
    assert not is_loopback_host_header(host)


def test_check_fetch_metadata_blocks_cross_site_and_allows_safe_paths() -> None:
    policy = IngressPolicy(allowed_origins=frozenset({"https://app.example.test"}))

    blocked_post = check_fetch_metadata(
        "POST",
        {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example.test"},
        policy=policy,
    )
    assert blocked_post.allowed is False
    assert blocked_post.status_code == 403

    blocked_api_get = check_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"},
        is_navigation=False,
        policy=policy,
    )
    assert blocked_api_get.allowed is False
    assert blocked_api_get.status_code == 403

    allowed_same_origin = check_fetch_metadata(
        "POST",
        {"Sec-Fetch-Site": "same-origin", "Origin": "https://app.example.test"},
        policy=policy,
    )
    assert allowed_same_origin.allowed is True

    allowed_nav = check_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
        is_navigation=True,
        policy=policy,
    )
    assert allowed_nav.allowed is True

    blocked_missing = check_fetch_metadata("POST", {}, policy=policy)
    assert blocked_missing.allowed is False

    allowed_non_browser = check_fetch_metadata("POST", {}, allow_missing_non_browser=True, policy=policy)
    assert allowed_non_browser.allowed is True

    blocked_unknown = check_fetch_metadata("GET", {"Sec-Fetch-Site": "weird"}, policy=policy)
    assert blocked_unknown.allowed is False


def test_check_fetch_metadata_negative_controls_nav_allowlist_and_malformed_origin() -> None:
    policy = IngressPolicy(allowed_origins=frozenset({"https://app.example.test"}))

    # Cross-site navigation must require BOTH Sec-Fetch-Mode == navigate AND Sec-Fetch-Dest == document.
    iframe_nav = check_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
        is_navigation=True,
        policy=policy,
    )
    assert iframe_nav.allowed is False
    assert iframe_nav.status_code == 403

    missing_mode_nav = check_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"},
        is_navigation=True,
        policy=policy,
    )
    assert missing_mode_nav.allowed is False
    assert missing_mode_nav.status_code == 403

    missing_dest_nav = check_fetch_metadata(
        "GET",
        {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
        is_navigation=True,
        policy=policy,
    )
    assert missing_dest_nav.allowed is False
    assert missing_dest_nav.status_code == 403

    # Non-empty allowed_origins whose entries are all invalid must fail closed, never reflect Host.
    bad_allowlist_policy = IngressPolicy(allowed_origins=frozenset({"not-an-origin", "http://[::1"}))
    bad_allowlist_decision = check_fetch_metadata(
        "POST",
        {
            "Host": "app.example.test",
            "Origin": "https://app.example.test",
            "Sec-Fetch-Site": "same-origin",
        },
        policy=bad_allowlist_policy,
    )
    assert bad_allowlist_decision.allowed is False
    assert bad_allowlist_decision.status_code == 403

    # Malformed Origin authorities must return a 403 GuardDecision instead of raising ValueError.
    for malformed_origin in ("http://[::1", "http://bad:port", "https://exa[mple.test"):
        decision = check_fetch_metadata(
            "POST",
            {"Origin": malformed_origin, "Sec-Fetch-Site": "same-origin"},
            policy=policy,
        )
        assert decision.allowed is False
        assert decision.status_code == 403
        assert decision.reason == "invalid_origin"

        ws_decision = check_ws_origin({"Origin": malformed_origin}, {"https://app.example.test"})
        assert ws_decision.allowed is False
        assert ws_decision.status_code == 403
        assert ws_decision.reason == "invalid_origin"


def test_check_ws_origin_fails_closed_even_on_loopback() -> None:
    allow = {"http://127.0.0.1:8850", "https://app.example.test"}

    assert check_ws_origin({"Host": "127.0.0.1:8850"}, allow).allowed is False
    assert check_ws_origin({"Origin": ""}, allow).allowed is False
    assert check_ws_origin({"Origin": "null"}, allow).allowed is False
    assert check_ws_origin({"Origin": "http://127.0.0.1:9999"}, allow).allowed is False
    assert check_ws_origin({"Origin": "https://evil.example.test"}, allow).allowed is False
    assert check_ws_origin({"Origin": "http://127.0.0.1:8850"}, allow).allowed is True
    assert check_ws_origin({"Origin": "https://app.example.test:443"}, allow).allowed is True


@pytest.mark.parametrize(
    "bad_target",
    [
        "//evil.com",
        "/%2f/evil.com",
        "/%252f/evil.com",
        "https://evil.com",
        "/\\evil.com",
        "/%5cevil.com",
        "relative/no-leading-slash",
        "/bad\r\nHeader: 1",
        None,
        "",
    ],
)
def test_check_safe_next_url_rejects_open_redirects(bad_target: str | None) -> None:
    assert check_safe_next_url(bad_target, default="/home") == "/home"


def test_check_safe_next_url_accepts_relative_paths_and_sanitizes_bad_default() -> None:
    assert check_safe_next_url("/workspace?x=1&y=2#top") == "/workspace?x=1&y=2#top"
    assert check_safe_next_url("//evil.com", default="//also-evil.com") == "/"


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8080/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://[::1]/local",
        "http://[::ffff:127.0.0.1]/mapped",
        "http://localhost/admin",
        "file:///etc/passwd",
        "https://user:pass@93.184.216.34/secret",
    ],
)
def test_validate_egress_url_blocks_private_schemes_and_credentials(blocked_url: str) -> None:
    ok, reason = validate_egress_url(blocked_url)
    assert ok is False, f"expected {blocked_url} to be blocked"
    assert reason


def test_validate_egress_url_default_dns_and_malformed_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    # Malformed URL authorities must return (False, "invalid_url") cleanly without raising.
    for malformed in ("http://[::1", "http://bad:port/", "https://exa[mple.test/path"):
        ok, reason = validate_egress_url(malformed)
        assert (ok, reason) == (False, "invalid_url")

    # Default resolve_dns=True must resolve domains and fail closed on private or unresolved DNS.
    called_hosts: list[str] = []

    def fake_getaddrinfo(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        called_hosts.append(host)
        if host == "internal.example.invalid":
            return [(2, 1, 6, "", ("127.0.0.1", 0))]
        raise OSError("name not resolved")

    monkeypatch.setattr("mpcore.http_guard.socket.getaddrinfo", fake_getaddrinfo)

    ok_priv, reason_priv = validate_egress_url("https://internal.example.invalid/secret")
    assert ok_priv is False
    assert "loopback" in reason_priv
    assert "internal.example.invalid" in called_hosts

    ok_unres, reason_unres = validate_egress_url("https://nonexistent.example.invalid/data")
    assert ok_unres is False
    assert "DNS" in reason_unres
    assert "nonexistent.example.invalid" in called_hosts


def test_validate_egress_url_dns_resolution_and_allowlist() -> None:
    ok_pub, _ = validate_egress_url("https://93.184.216.34/doc")
    assert ok_pub is True

    ok_priv_dns, reason_priv = validate_egress_url(
        "https://rebind.example.test/data",
        resolver=lambda _host: ["93.184.216.34", "10.1.2.3"],
    )
    assert ok_priv_dns is False
    assert "private" in reason_priv

    def failing_dns(_host: str) -> list[str]:
        raise OSError("temporary failure in name resolution")

    ok_fail, reason_fail = validate_egress_url("https://unknown.example.test", resolver=failing_dns)
    assert ok_fail is False
    assert "DNS" in reason_fail

    ok_public_dns, _ = validate_egress_url(
        "https://docs.example.test/page",
        policy=EgressPolicy(allowed_hosts=frozenset({"docs.example.test"})),
        resolver=lambda _host: ["93.184.216.34"],
    )
    assert ok_public_dns is True

    ok_off_allowlist, _ = validate_egress_url(
        "https://other.example.test/page",
        policy=EgressPolicy(allowed_hosts=frozenset({"docs.example.test"})),
        resolver=lambda _host: ["93.184.216.34"],
    )
    assert ok_off_allowlist is False


def test_error_envelope_shape() -> None:
    env = error_envelope(409, "cas_conflict", "stale revision", details={"current_rev": "abc"})
    assert env == {
        "error": {
            "status": 409,
            "code": "cas_conflict",
            "message": "stale revision",
            "details": {"current_rev": "abc"},
        }
    }


class _SampleConfig(BaseModel):
    port: int
    mode: str = "safe"


def test_config_endpoint_adapter_get_degraded_live_and_post_cas_conflict(tmp_path: Path) -> None:
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(json.dumps({"port": 8850, "mode": "safe"}), encoding="utf-8")
    store = ResourceStore(ResourceSpec(path=cfg_path, codec="json", schema=_SampleConfig))
    endpoint = ConfigEndpointAdapter(store)

    def broken_probe() -> dict[str, Any]:
        raise RuntimeError("daemon unreachable")

    status_get, body_get = endpoint.handle_get(live_probe=broken_probe)
    assert status_get == 200
    assert body_get["value"] == {"port": 8850, "mode": "safe"}
    assert body_get["live"]["status"] == "degraded"
    assert "daemon unreachable" in body_get["live"]["error"]
    rev1 = body_get["rev"]

    status_ok, body_ok = endpoint.handle_post({"expected_rev": rev1, "value": {"port": 8851, "mode": "fast"}})
    assert status_ok == 200
    assert body_ok["value"] == {"port": 8851, "mode": "fast"}
    assert body_ok["rev"] != rev1

    # Negative control: omitting expected_rev (or passing null/non-string) returns 400 with no overwrite.
    status_missing_rev, body_missing_rev = endpoint.handle_post({"value": {"port": 7777, "mode": "silent"}})
    assert status_missing_rev == 400
    assert body_missing_rev["error"]["code"] == "missing_expected_rev"
    assert store.read().value == _SampleConfig(port=8851, mode="fast")

    status_null_rev, body_null_rev = endpoint.handle_post(
        {"expected_rev": None, "value": {"port": 7777, "mode": "silent"}}
    )
    assert status_null_rev == 400
    assert body_null_rev["error"]["code"] == "invalid_expected_rev"
    assert store.read().value == _SampleConfig(port=8851, mode="fast")

    # Negative control: stale expected_rev must map to 409 and preserve committed state.
    status_stale, body_stale = endpoint.handle_post({"expected_rev": rev1, "value": {"port": 9999, "mode": "stale"}})
    assert status_stale == 409
    assert body_stale["error"]["code"] == "cas_conflict"
    assert body_stale["error"]["details"]["current_rev"] == body_ok["rev"]
    assert store.read().value == _SampleConfig(port=8851, mode="fast")


def test_resolve_egress_url_and_create_pinned_transport_prevents_dns_rebinding() -> None:
    import httpcore
    import httpx
    from mpcore.http_guard import create_pinned_transport, resolve_egress_url

    decision = resolve_egress_url(
        "https://api.example.test/v1/items?a=1",
        resolver=lambda _host: ["93.184.216.34", "93.184.216.34"],
    )
    assert decision.allowed is True
    assert decision.hostname == "api.example.test"
    assert decision.port == 443
    assert decision.resolved_ips == ("93.184.216.34",)
    assert decision.url == "https://api.example.test/v1/items?a=1"

    dialed: list[tuple[str, int]] = []

    class _RecordingBackend(httpcore.NetworkBackend):
        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            dialed.append((host, port))
            raise httpcore.ConnectError("dial intercepted")

        def connect_unix_socket(self, path, timeout=None, socket_options=None):
            raise AssertionError("unix socket must not be called")

        def sleep(self, seconds):
            return None

    transport = create_pinned_transport(decision, backend_factory=_RecordingBackend)
    try:
        with httpx.Client(transport=transport) as client:
            with pytest.raises(httpx.ConnectError):
                client.get(decision.url)
            # Mismatched host/port must be rejected BEFORE dialing anything.
            with pytest.raises(httpx.ConnectError):
                client.get("https://evil.example.test/v1/items")
    finally:
        transport.close()
    assert dialed == [("93.184.216.34", 443)]

    denied = resolve_egress_url("https://127.0.0.1/secret")
    assert denied.allowed is False
    with pytest.raises(ValueError):
        create_pinned_transport(denied)

    # Deprecated IPv6 site-local addresses (fec0::1) must be rejected both literally and via DNS.
    assert resolve_egress_url("https://[fec0::1]/push").allowed is False
    assert resolve_egress_url("https://push.example.test/sub", resolver=lambda _h: ["fec0::1"]).allowed is False

    # Real loopback HTTP 200 round-trip via create_pinned_transport with allow_private=True
    # verifies resp.status mapping and Host preservation end-to-end.
    from http.server import BaseHTTPRequestHandler, HTTPServer as StdHTTPServer
    import threading

    seen_hosts: list[str] = []

    class _OkHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_hosts.append(self.headers.get("Host", ""))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return None

    httpd = StdHTTPServer(("127.0.0.1", 0), _OkHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        local_decision = resolve_egress_url(
            f"http://pinned.example.test:{port}/ping",
            policy=EgressPolicy(allow_private=True, allowed_schemes=frozenset({"http"})),
            resolver=lambda _h: ["127.0.0.1"],
        )
        assert local_decision.allowed is True
        local_transport = create_pinned_transport(local_decision)
        try:
            with httpx.Client(transport=local_transport) as client:
                resp = client.get(local_decision.url)
                assert resp.status_code == 200
                assert resp.json() == {"ok": True}
        finally:
            local_transport.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
    assert seen_hosts == [f"pinned.example.test:{port}"]


def test_config_endpoint_adapter_validation_and_optional_create(tmp_path: Path) -> None:
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(json.dumps({"port": 8851, "mode": "fast"}), encoding="utf-8")
    store = ResourceStore(ResourceSpec(path=cfg_path, codec="json", schema=_SampleConfig))
    endpoint = ConfigEndpointAdapter(store)
    body_ok = store.read()
    secret_canary = "CANARY_TOKEN_DO_NOT_ECHO_987654"
    status_bad, body_bad = endpoint.handle_post({"expected_rev": body_ok.rev, "value": {"port": secret_canary}})
    assert status_bad == 400
    assert body_bad["error"]["code"] == "validation_error"
    assert secret_canary not in json.dumps(body_bad)
    assert body_bad["error"]["details"][0]["loc"] == ["port"]
    assert "input" not in body_bad["error"]["details"][0]
    assert store.read().value == _SampleConfig(port=8851, mode="fast")

    # Empty string expected_rev acts as create-new precondition on optional missing store.
    new_cfg_path = tmp_path / "new_settings.json"
    new_store = ResourceStore(ResourceSpec(path=new_cfg_path, codec="json", schema=_SampleConfig, optional=True))
    new_endpoint = ConfigEndpointAdapter(new_store)
    status_create, body_create = new_endpoint.handle_post({"expected_rev": "", "value": {"port": 8852, "mode": "safe"}})
    assert status_create == 200
    assert body_create["value"] == {"port": 8852, "mode": "safe"}

    # Trusted internal caller opt-in allow_unconditional=True succeeds when expected_rev is omitted.
    status_uncond, body_uncond = endpoint.handle_post(
        {"value": {"port": 8853, "mode": "safe"}},
        allow_unconditional=True,
    )
    assert status_uncond == 200
    assert body_uncond["value"] == {"port": 8853, "mode": "safe"}
