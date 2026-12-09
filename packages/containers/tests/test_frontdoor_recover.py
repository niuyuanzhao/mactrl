"""Isolated unit tests for FrontdoorRecoveryMonitor and its CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from mpcore.process import ProcessResult
from mpcontainers.frontdoor_recover import FrontdoorRecoverConfig, FrontdoorRecoveryMonitor, main
from mpcontainers.specs import OrbStackStatus


def _res(argv, stdout=b"", *, code=0, timed_out=False):
    return ProcessResult(
        argv=list(argv),
        returncode=code,
        stdout=stdout,
        stderr=b"",
        timed_out=timed_out,
        duration_ms=1.0,
    )


FRONT_ID = "f" * 12
IDLE = b"  1 /sbin/launchd\n 77 /usr/bin/python3 -m mpcontainers.frontdoor_recover --loop\n"
BREW = IDLE + b" 88 /opt/homebrew/Library/Homebrew/vendor/portable-ruby/current/bin/ruby " \
    b"/opt/homebrew/Library/Homebrew/brew.rb upgrade\n"


def _lookup(argv):
    """Answer the label-based frontdoor container lookup; None for other commands."""
    if "ps" in argv and "--quiet" in argv:
        assert "label=com.docker.compose.project=mactrl-gateway" in argv
        assert "label=com.docker.compose.service=frontdoor" in argv
        return _res(argv, FRONT_ID.encode() + b"\n")
    return None


class _StubOrbStack:
    def __init__(self, result: OrbStackStatus) -> None:
        self.result = result
        self.calls = 0

    def ensure_started(self) -> OrbStackStatus:
        self.calls += 1
        return self.result


def test_frontdoor_recover_requires_two_consecutive_stopped_polls_before_starting() -> None:
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(list(argv))
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Stopped\n")
        if argv[0] == "/bin/ps":
            return _res(argv, IDLE)
        if (found := _lookup(argv)) is not None:
            return found
        if argv[-3:] == ["/frontdoor", "ctl", "status"]:
            return _res(argv, json.dumps({"state": "serving", "owner": "", "worker_boot": "v1"}).encode())
        raise AssertionError(f"Unexpected argv: {argv}")

    orb = _StubOrbStack(OrbStackStatus(app_running=True, docker_ready=True))
    recovered: list[dict] = []
    monitor = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(stopped_threshold=2),
        runner=runner,
        recover_callback=recovered.append,
        orbstack_adapter=orb,  # type: ignore[arg-type]
    )

    first = monitor.poll_once()
    assert first["action"] == "orbstack_stopped_waiting"
    assert first["consecutive_stopped"] == 1
    assert orb.calls == 0

    second = monitor.poll_once()
    assert second["orbstack_started"] is True
    assert second["action"] == "orbstack_started"
    assert orb.calls == 1
    assert recovered == []


def test_frontdoor_recover_skips_before_orbctl_or_recovery_when_update_active(tmp_path: Path) -> None:
    import fcntl
    import os

    lock_file = tmp_path / "update.lock"
    lock_file.write_text("updating\n", encoding="utf-8")
    held = os.open(lock_file, os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)

    runner_calls: list[list[str]] = []

    def runner(argv):
        runner_calls.append(list(argv))
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        return _res(argv, json.dumps({"state": "holding", "owner": "", "worker_boot": ""}).encode())

    orb = _StubOrbStack(OrbStackStatus(app_running=True, docker_ready=True))
    recovered: list[dict] = []
    monitor = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(update_lock_path=lock_file),
        runner=runner,
        recover_callback=recovered.append,
        orbstack_adapter=orb,  # type: ignore[arg-type]
    )

    # Even if a previous poll incremented _consecutive_stopped, active update resets it
    # and skips before touching orbctl, OrbStack start, or cold-holding recovery.
    monitor._consecutive_stopped = 1
    for _ in range(3):
        outcome = monitor.poll_once()
        assert outcome["action"] == "skipped_update_active"
        assert outcome["update_active"] is True
        assert outcome["orbstack_started"] is False
        assert outcome["recovered"] is False
        assert monitor.consecutive_stopped == 0
    assert runner_calls == []
    assert orb.calls == 0
    assert recovered == []
    os.close(held)

    # Same short-circuit via update_in_progress predicate even when OrbStack is Running and frontdoor is cold-holding.
    pred_monitor = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(),
        runner=runner,
        recover_callback=recovered.append,
        orbstack_adapter=orb,  # type: ignore[arg-type]
        update_in_progress=lambda: True,
    )
    outcome2 = pred_monitor.poll_once()
    assert outcome2["action"] == "skipped_update_active"
    assert outcome2["update_active"] is True
    assert runner_calls == []
    assert recovered == []


def test_frontdoor_recover_invokes_callback_only_on_cold_holding_without_owner() -> None:
    statuses = [
        {"state": "holding", "owner": "release-1", "worker_generation": ""},
        {"state": "holding", "owner": "", "worker_generation": "worker-v2"},
        {"state": "holding", "owner": "", "worker_boot": "boot-123"},
        {"state": "serving", "owner": "", "worker_generation": "worker-v2"},
        {"state": "holding", "owner": "", "worker_generation": ""},
    ]
    idx = {"i": 0}

    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if (found := _lookup(argv)) is not None:
            return found
        if argv[-3:] == ["/frontdoor", "ctl", "status"]:
            assert argv[:6] == ["docker", "--context", "orbstack", "exec", FRONT_ID, "/frontdoor"]
            payload = statuses[idx["i"]]
            idx["i"] += 1
            return _res(argv, json.dumps(payload).encode())
        raise AssertionError(f"Unexpected argv: {argv}")

    recovered: list[dict] = []
    monitor = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(),
        runner=runner,
        recover_callback=recovered.append,
    )

    for _ in range(4):
        assert monitor.poll_once()["action"] == "noop"
    assert recovered == []

    fourth = monitor.poll_once()
    assert fourth["action"] == "recovered"
    assert fourth["recovered"] is True
    assert len(recovered) == 1
    assert recovered[0]["state"] == "holding"


def test_frontdoor_recover_surfaces_callback_and_orbstack_failures() -> None:
    def failing_orb_runner(argv):
        return _res(argv, b"Stopped\n")

    orb_fail = _StubOrbStack(OrbStackStatus(app_running=False, docker_ready=False, detail="timeout"))
    m1 = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(stopped_threshold=1),
        runner=failing_orb_runner,
        orbstack_adapter=orb_fail,  # type: ignore[arg-type]
    )
    out1 = m1.poll_once()
    assert out1["action"] == "orbstack_start_failed"
    assert out1["error"] == "timeout"

    def cold_runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if (found := _lookup(argv)) is not None:
            return found
        return _res(argv, json.dumps({"state": "holding", "owner": None, "worker_boot": None}).encode())

    def boom(_payload):
        raise RuntimeError("activate failed")

    m2 = FrontdoorRecoveryMonitor(runner=cold_runner, recover_callback=boom)
    out2 = m2.poll_once()
    assert out2["action"] == "recover_failed"
    assert out2["recovered"] is False
    assert out2["error"] == "activate failed"


def test_frontdoor_recover_config_validation_and_cli_once_and_loop(capsys) -> None:
    with pytest.raises(ValidationError):
        FrontdoorRecoverConfig(service="-bad")
    with pytest.raises(ValidationError):
        FrontdoorRecoverConfig(project_name="Bad Project")
    with pytest.raises(ValidationError):
        FrontdoorRecoverConfig(poll_interval_seconds=0)

    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if (found := _lookup(argv)) is not None:
            return found
        return _res(argv, json.dumps({"state": "holding", "owner": "", "worker_generation": ""}).encode())

    called: list[dict] = []
    notes: list[str] = []
    rc = main(["--once", "--service", "frontdoor"], runner=runner, recover_callback=called.append,
              notifier=notes.append)
    assert rc == 0
    assert len(called) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "recovered"

    sleeps: list[float] = []
    rc_loop = main(
        ["--loop", "--max-iterations", "2", "--interval", "5"],
        runner=runner,
        recover_callback=called.append,
        sleep_fn=sleeps.append,
        notifier=notes.append,
    )
    assert rc_loop == 0
    assert sleeps == [5.0]
    assert len(called) == 3


def test_frontdoor_lookup_requires_exactly_one_labelled_container() -> None:
    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if "ps" in argv:
            return _res(argv, (FRONT_ID + "\n" + "e" * 12 + "\n").encode())
        raise AssertionError(f"exec must not run without a unique container: {argv}")

    assert FrontdoorRecoveryMonitor(runner=runner, recover_callback=lambda _: None).poll_once()["action"] == (
        "frontdoor_unreachable")


def test_update_lock_counts_only_while_held(tmp_path: Path) -> None:
    import fcntl
    import os

    from mpcontainers.frontdoor_recover import lock_held

    path = tmp_path / "apply.lock"
    assert lock_held(path) is False
    path.write_text("")
    assert lock_held(path) is False  # A stale file left behind by a finished update is not an update.
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert lock_held(path) is True
    finally:
        os.close(fd)
    assert lock_held(path) is False


def test_failures_notify_once_and_recovery_notifies(tmp_path: Path) -> None:
    from mpcontainers.frontdoor_recover import last_stop_evidence

    results = iter([RuntimeError("activate failed"), RuntimeError("again"), None])

    def callback(_status):
        item = next(results)
        if item is not None:
            raise item

    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if (found := _lookup(argv)) is not None:
            return found
        return _res(argv, json.dumps({"state": "holding", "owner": "", "worker_generation": ""}).encode())

    notes: list[str] = []
    rc = main(["--loop", "--max-iterations", "3"], runner=runner, recover_callback=callback,
              sleep_fn=lambda _: None, notifier=notes.append)
    assert rc == 0 and len(notes) == 2 and "failed" in notes[0] and "Recovered" in notes[1]
    logs = tmp_path / "log"
    logs.mkdir()
    (logs / "vmgr.log").write_text("ok\n\x1b[31m[VM] stopped\x1b[0m\nnoise\nReceived signal, requesting stop\n")
    assert last_stop_evidence(logs) == "[VM] stopped | Received signal, requesting stop"


def _stopped_then_running(listing):
    state = {"orb": b"Stopped\n"}

    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, state["orb"])
        if argv[0] == "/bin/ps":
            return listing(argv) if callable(listing) else _res(argv, listing)
        if (found := _lookup(argv)) is not None:
            return found
        return _res(argv, json.dumps({"state": "holding", "owner": "", "worker_generation": ""}).encode())

    return state, runner


def test_running_homebrew_blocks_orbstack_autostart_but_not_frontdoor_recovery() -> None:
    state, runner = _stopped_then_running(BREW)
    orb = _StubOrbStack(OrbStackStatus(app_running=True, docker_ready=True))
    recovered: list[dict] = []
    monitor = FrontdoorRecoveryMonitor(FrontdoorRecoverConfig(stopped_threshold=1), runner=runner,
                                       orbstack_adapter=orb, recover_callback=recovered.append)  # type: ignore[arg-type]
    first = monitor.poll_once()
    assert first["action"] == "orbstack_stopped_update_running" and "brew.rb upgrade" in first["busy_process"]
    assert orb.calls == 0 and monitor.consecutive_stopped == 0
    state["orb"] = b"Running\n"  # Homebrew finished upgrading OrbStack; the frontdoor came back cold.
    assert monitor.poll_once()["action"] == "recovered" and len(recovered) == 1


def test_idle_machine_starts_orbstack_and_reports_the_vm_owner() -> None:
    _, runner = _stopped_then_running(IDLE)
    orb = _StubOrbStack(OrbStackStatus(app_running=True, docker_ready=True,
                                       vm_owner="vmgr=9 responsible=8 (/x/OrbStack) ok"))
    monitor = FrontdoorRecoveryMonitor(FrontdoorRecoverConfig(stopped_threshold=1), runner=runner,
                                       orbstack_adapter=orb, recover_callback=lambda _: None)  # type: ignore[arg-type]
    outcome = monitor.poll_once()
    assert orb.calls == 1 and outcome["orbstack_owner"].endswith(" ok") and outcome["recovered"] is True


def test_busy_process_ignores_itself_and_fails_closed_without_a_listing() -> None:
    from mpcontainers.frontdoor_recover import busy_process

    own = lambda argv: _res(argv, b" 42 /bin/zsh -c brew.rb-like Library/Homebrew/brew.rb\n")  # noqa: E731
    assert busy_process(["Library/Homebrew/brew.rb"], own, own_pid=42) is None
    assert busy_process(["Library/Homebrew/brew.rb"], own, own_pid=1).startswith("/bin/zsh")
    failed = lambda argv: _res(argv, code=1)  # noqa: E731
    assert busy_process(["x"], failed) == "process list unavailable"
    assert busy_process([], failed) is None


def test_cli_reads_legacy_update_commands_from_the_profile(tmp_path: Path, monkeypatch, capsys) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    profile = tmp_path / "machine.json"
    profile.write_text(json.dumps({"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
                                   "containers": {"legacy": {"update_processes": ["~/legacy/update.sh"]}}}))
    listing = IDLE + f" 90 /bin/bash {home}/legacy/update.sh docker upgrade\n".encode()
    _, runner = _stopped_then_running(listing)
    rc = main(["--once", "--stopped-threshold", "1", "--profile", str(profile)], runner=runner,
              recover_callback=lambda _: None, notifier=lambda _: None)
    outcome = json.loads(capsys.readouterr().out)
    assert rc == 0 and outcome["action"] == "orbstack_stopped_update_running"
    assert outcome["busy_process"].endswith("legacy/update.sh docker upgrade")
    # Negative control: without the profile the legacy script is not a marker.
    rc = main(["--once", "--stopped-threshold", "1", "--no-autostart"], runner=runner, notifier=lambda _: None)
    assert json.loads(capsys.readouterr().out)["action"] == "orbstack_autostart_disabled"
    profile.write_text("{not json")
    assert main(["--once", "--profile", str(profile)], runner=runner) == 2
    assert json.loads(capsys.readouterr().out)["action"] == "profile_invalid"


def test_cli_accepts_standalone_stacks_yaml_in_profile_flag_and_recovers(tmp_path: Path, monkeypatch, capsys) -> None:
    """`frontdoor_recover --profile .../stacks.yaml` must work for standalone stacks.yaml (not just nested profile)."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    stacks_cfg = tmp_path / "stacks.yaml"
    stacks_cfg.write_text(
        f"state_dir: '{{home}}/state'\n"
        f"cache_dir: '{{home}}/cache'\n"
        f"compose_dir: '{compose_dir}'\n"
        f"legacy:\n"
        f"  update_processes:\n"
        f"    - '{{home}}/legacy/update.sh'\n"
        f"stacks:\n"
        f"  gateway:\n"
        f"    enabled: true\n"
        f"    deploy_hook: ['{{local_bin}}/mactrl-gateway-release']\n",
        encoding="utf-8",
    )
    listing = IDLE + f" 90 /bin/bash {home}/legacy/update.sh docker upgrade\n".encode()
    _, runner = _stopped_then_running(listing)
    rc = main(["--once", "--stopped-threshold", "1", "--profile", str(stacks_cfg)], runner=runner,
              recover_callback=lambda _: None, notifier=lambda _: None)
    outcome = json.loads(capsys.readouterr().out)
    assert rc == 0 and outcome["action"] == "orbstack_stopped_update_running"
    assert outcome["busy_process"].endswith("legacy/update.sh docker upgrade")

    # Verify _profile_recover loads standalone stacks.yaml without "container module is not enabled".
    from mpcontainers import frontdoor_recover as fr
    from mpcontainers.lifecycle import ContainerManager

    recovered_called: list[str] = []
    monkeypatch.setattr(ContainerManager, "frontdoor_recover", lambda self: recovered_called.append(str(self.resolved.data_root)))
    cb = fr._profile_recover(stacks_cfg)
    cb({"state": "holding"})
    assert recovered_called == [str(home / "state" / "containers")]


def test_frontdoor_recover_detects_stopped_exited_frontdoor_container() -> None:
    """D-22: exited frontdoor container triggers recovery when OrbStack is Running and idle."""
    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if argv[0] == "/bin/ps":
            return _res(argv, IDLE)
        if "ps" in argv and "--all" in argv:
            return _res(argv, FRONT_ID.encode() + b"\n")
        if "ps" in argv and "--quiet" in argv:
            return _res(argv, b"")
        raise AssertionError(f"Unexpected argv: {argv}")

    recovered: list[dict] = []
    monitor = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(),
        runner=runner,
        recover_callback=recovered.append,
    )
    outcome = monitor.poll_once()
    assert outcome["action"] == "recovered" and outcome["recovered"] is True
    assert len(recovered) == 1 and recovered[0]["state"] == "exited" and recovered[0]["container_id"] == FRONT_ID


def test_frontdoor_recover_releases_orphaned_owner_left_by_dead_observer(tmp_path: Path) -> None:
    """D-11: holding frontdoor with a non-blank owner whose observer is dead triggers orphan recovery."""
    import fcntl
    import os

    deploy_dir = tmp_path / "deploy"
    deploy_dir.mkdir()
    (deploy_dir / "transaction.json").write_text(json.dumps({
        "version": 1, "owner": "dead-owner", "phase": "holding", "observer_pid": 999999,
    }))
    lock_file = deploy_dir / "observer.lock"
    lock_file.write_text("")

    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if (found := _lookup(argv)) is not None:
            return found
        if argv[-3:] == ["/frontdoor", "ctl", "status"]:
            return _res(argv, json.dumps({"state": "holding", "owner": "dead-owner", "worker_boot": "b1"}).encode())
        raise AssertionError(f"Unexpected argv: {argv}")

    recovered: list[dict] = []
    monitor = FrontdoorRecoveryMonitor(
        FrontdoorRecoverConfig(deploy_state_dir=deploy_dir),
        runner=runner,
        recover_callback=recovered.append,
    )

    # While observer.lock IS held by a live observer, never touch the hold.
    fd = os.open(lock_file, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert monitor.poll_once()["action"] == "noop"
        assert recovered == []
    finally:
        os.close(fd)

    # Once observer.lock is unlocked and observer_pid is dead, recover with orphaned_owner=True.
    outcome = monitor.poll_once()
    assert outcome["action"] == "recovered" and outcome["recovered"] is True
    assert len(recovered) == 1 and recovered[0].get("orphaned_owner") is True


def test_frontdoor_recover_hydrates_dataless_profile_with_retry(tmp_path: Path, monkeypatch, capsys) -> None:
    """D-22: dataless iCloud profile is hydrated in place via ensure_local + short retry rather than exiting 2."""
    import errno

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    profile = tmp_path / "stacks.yaml"
    profile.write_text(
        f"state_dir: '{tmp_path / 'state'}'\n"
        f"cache_dir: '{tmp_path / 'cache'}'\n"
        f"stacks: {{}}\n",
        encoding="utf-8",
    )
    hydrate_calls: list[Path] = []
    sleeps: list[float] = []

    def flaky_ensure_local(path: Path) -> bool:
        hydrate_calls.append(Path(path))
        if len(hydrate_calls) == 1:
            raise OSError(errno.EDEADLK, "dataless placeholder still downloading", str(path))
        return True

    def runner(argv):
        if list(argv) == ["orbctl", "status"]:
            return _res(argv, b"Running\n")
        if (found := _lookup(argv)) is not None:
            return found
        return _res(argv, json.dumps({"state": "serving", "owner": "", "worker_boot": "b1"}).encode())

    rc = main(
        ["--once", "--profile", str(profile)],
        runner=runner,
        recover_callback=lambda _: None,
        sleep_fn=sleeps.append,
        notifier=lambda _: None,
        ensure_local_fn=flaky_ensure_local,
    )
    assert rc == 0
    assert len(hydrate_calls) == 2 and hydrate_calls[0] == profile
    assert sleeps == [1.0]
    assert json.loads(capsys.readouterr().out)["action"] == "noop"

