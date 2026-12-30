"""Tests and negative controls for Wave 1A shared mpcore primitives."""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mpcore.cache import (
    CoalescedWriter,
    EvictionEntry,
    PoolBusyError,
    PoolClosedError,
    WorkPool,
    select_evictions_under_budget,
)
from mpcore.fs import (
    DigestMismatchError,
    QuarantineOutcome,
    load_json_object,
    sha256_hex,
    stat_passive,
    strip_quarantine,
    strip_quarantine_detailed,
    write_json_private,
)
from mpcore.http_guard import (
    DirectLoopbackPolicy,
    asset_response_headers,
    direct_loopback,
)
from mpcore.launchd import (
    DeclaredServiceTarget,
    ServiceSpec,
    reconcile_declared_service,
    render_plist_bytes,
    retired_system_steps,
)
from mpcore.process import (
    ProcessResult,
    ResidentProcess,
    descendants,
    process_table,
    stream_async_process_lines,
    terminate_async_child,
    tree_descendants,
)
from mpcore.scoped_fs import open_beneath_root, open_scoped_root, stage_and_publish_pinned
from mpcore.sqlite import open_readonly
from mpcore.tmux import TmuxClient, TmuxTarget, probe_server_pid


def _proc(argv: list[str], returncode: int | None = 0, stdout: bytes = b"", stderr: bytes = b"", timed_out: bool = False) -> ProcessResult:
    return ProcessResult(argv=argv, returncode=returncode, stdout=stdout, stderr=stderr, timed_out=timed_out, duration_ms=1.0)


# --- HTTP guard ---


def test_direct_loopback_enforces_host_peer_and_forbidden_headers() -> None:
    assert direct_loopback("127.0.0.1", [("Host", "127.0.0.1:8850")]).allowed
    assert direct_loopback("::1", [("Host", "[::1]:8850")]).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "127.0.0.1")], serve_entrance=True).allowed
    assert not direct_loopback("127.0.0.1", []).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "127.0.0.1"), ("Host", "127.0.0.1")]).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "localhost:99999")]).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "127.0.0.1"), ("X-Forwarded-For", "")]).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "127.0.0.1"), ("Sec-Fetch-Site", "")]).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "127.0.0.1"), ("Origin", "")]).allowed

    # Distinct surface profiles stay explicit and fail closed where expected.
    assert not direct_loopback("127.0.0.2", [("Host", "localhost")]).allowed
    assert direct_loopback("127.0.0.2", [("Host", "localhost")], policy=DirectLoopbackPolicy.voice()).allowed
    assert direct_loopback("::ffff:127.0.0.1", [("Host", "localhost")], policy=DirectLoopbackPolicy.voice()).allowed
    assert not direct_loopback("::ffff:127.0.0.1", [("Host", "localhost")], policy=DirectLoopbackPolicy.explainer()).allowed
    assert not direct_loopback("127.0.0.1", [("Host", " localhost ")], policy=DirectLoopbackPolicy.explainer()).allowed
    assert direct_loopback("127.0.0.1", [("Host", "localhost.")], policy=DirectLoopbackPolicy.icloud()).allowed
    assert not direct_loopback("127.0.0.1", [("Host", "localhost.")]).allowed


def test_asset_response_headers_sandbox_and_attachment() -> None:
    png = asset_response_headers("figure.png")
    assert png["Content-Type"] == "image/png"
    assert png["Content-Security-Policy"] == "sandbox; default-src 'none'"
    assert png["X-Content-Type-Options"] == "nosniff"
    assert png["Cache-Control"] == "no-store"
    assert "Content-Disposition" not in png

    html = asset_response_headers("note.html", cache_policy="private, max-age=86400")
    assert html["Content-Type"] == "text/html"
    assert html["Content-Disposition"] == "attachment"
    assert html["Cache-Control"] == "private, max-age=86400"

    unknown = asset_response_headers("blob.unknownext")
    assert unknown["Content-Type"] == "application/octet-stream"
    assert unknown["Content-Disposition"] == "attachment"


# --- Filesystem and scoped descriptor publication ---


def test_stat_passive_raw_fields_quarantine_and_private_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "doc.txt"
    target.write_bytes(b"abc")
    calls = 0
    real_lstat = os.lstat

    def counting_lstat(path: Any) -> os.stat_result:
        nonlocal calls
        calls += 1
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", counting_lstat)
    observed = stat_passive(target)
    assert calls == 1
    expected = real_lstat(target)
    assert observed.mode == expected.st_mode
    assert observed.dev == expected.st_dev
    assert observed.ctime_ns == expected.st_ctime_ns

    app = tmp_path / "Tool.app"
    (app / "Contents").mkdir(parents=True)
    xattr_calls: list[list[str]] = []

    def runner(argv: list[str]) -> ProcessResult:
        xattr_calls.append(list(argv))
        if argv[1] == "-dr":
            return _proc(argv, 0)
        if argv[-1].endswith("Contents"):
            return _proc(argv, 0, stdout=b"com.apple.quarantine\n")
        return _proc(argv, 0, stdout=b"com.apple.provenance\n")

    assert strip_quarantine_detailed(app, runner=runner) == QuarantineOutcome("stripped")
    assert len(xattr_calls) == 3

    assert strip_quarantine_detailed(app, include_bundle_contents=False, runner=lambda argv: _proc(argv, 0)) == QuarantineOutcome("clean")
    failed = strip_quarantine_detailed(app, runner=lambda argv: _proc(argv, 1, stderr=b"denied"))
    assert failed.status == "failed" and failed.observation_failed and failed.detail == "denied"
    assert strip_quarantine(app, runner=lambda argv: _proc(argv, 0)) == (True, "")

    secret = tmp_path / "state.json"
    digest = write_json_private(secret, {"version": 1})
    assert stat.S_IMODE(os.lstat(secret).st_mode) == 0o600
    assert load_json_object(secret) == {"version": 1}
    assert load_json_object(tmp_path / "missing.json", missing={}) == {}
    with pytest.raises(DigestMismatchError):
        write_json_private(secret, {"version": 2}, expected_digest="0" * 64)
    write_json_private(secret, {"version": 2}, expected_digest=digest)
    secret.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError):
        load_json_object(secret)
    assert load_json_object(secret, on_invalid="default", default={"fallback": True}) == {"fallback": True}


def test_open_beneath_root_and_stage_publish_pinned_invariants(tmp_path: Path) -> None:
    root = tmp_path / "root"
    nested = root / "sub"
    nested.mkdir(parents=True)
    real_file = nested / "a.txt"
    real_file.write_bytes(b"hello")
    local_alias = nested / "alias.txt"
    local_alias.symlink_to("a.txt")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    escape_alias = nested / "escape.txt"
    escape_alias.symlink_to(outside)
    parent_escape = nested / "up.txt"
    parent_escape.symlink_to("../../outside.txt")

    with open_beneath_root(root, ("sub", "a.txt")) as fd:
        assert os.read(fd, 32) == b"hello"
    with pytest.raises(OSError) as err:
        with open_beneath_root(root, ("sub", "alias.txt")):
            pass
    assert err.value.errno == errno.ELOOP
    with open_beneath_root(root, ("sub", "alias.txt"), follow_final=True) as fd:
        assert os.read(fd, 32) == b"hello"
    with pytest.raises(ValueError):
        with open_beneath_root(root, ("sub", "escape.txt"), follow_final=True):
            pass
    with pytest.raises(ValueError):
        with open_beneath_root(root, ("sub", "up.txt"), follow_final=True):
            pass

    dir_fd = open_scoped_root(nested)
    try:
        d1 = stage_and_publish_pinned(dir_fd, "item.dat", b"one", file_mode=0o600, expect_absent=True)
        assert d1 == sha256_hex(b"one")
        assert stat.S_IMODE(os.lstat(nested / "item.dat").st_mode) == 0o600
        with pytest.raises(FileExistsError):
            stage_and_publish_pinned(dir_fd, "item.dat", b"two", expect_absent=True)
        with pytest.raises(DigestMismatchError):
            stage_and_publish_pinned(dir_fd, "item.dat", b"two", expected_digest="f" * 64)
        d2 = stage_and_publish_pinned(dir_fd, "item.dat", b"two", file_mode=0o644, expected_digest=d1)
        assert d2 == sha256_hex(b"two")
        assert (nested / "item.dat").read_bytes() == b"two"
        assert stat.S_IMODE(os.lstat(nested / "item.dat").st_mode) == 0o644
        with pytest.raises(ValueError):
            stage_and_publish_pinned(dir_fd, "alias.txt", b"overwrite")
        assert [p.name for p in nested.glob(".stage-*")] == []
    finally:
        os.close(dir_fd)


# --- Read-only SQLite ---


def test_open_readonly_never_creates_or_mutates_and_handles_special_chars(tmp_path: Path) -> None:
    missing = tmp_path / "absent.sqlite"
    with pytest.raises(FileNotFoundError):
        with open_readonly(missing):
            pass
    assert not missing.exists()

    source = tmp_path / "legacy #1?source.sqlite"
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO notes VALUES (1, 'ok')")
    conn.commit()
    conn.close()
    before = {p.name for p in tmp_path.iterdir()}

    with open_readonly(source, row_factory=sqlite3.Row) as ro:
        rows = ro.execute("SELECT title FROM notes").fetchall()
        assert [r["title"] for r in rows] == ["ok"]
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO notes VALUES (2, 'nope')")
    assert {p.name for p in tmp_path.iterdir()} == before
    with pytest.raises(sqlite3.ProgrammingError):
        ro.execute("SELECT 1")


# --- Process primitives ---


def test_resident_process_generation_fences_stale_idle_timer_and_enforces_deadline() -> None:
    worker_script = (
        "import sys, os\n"
        "sys.stderr.write('boot-' + ('x' * 50) + '\\n'); sys.stderr.flush()\n"
        "for line in sys.stdin:\n"
        "    sys.stdout.write(f'{os.getpid()}:{line}'); sys.stdout.flush()\n"
    )
    resident = ResidentProcess(idle_seconds=0.3, stderr_limit=16, grace=0.2)
    status = resident.status()
    assert not status["running"] and status["pid"] is None and status["stderr_tail"] == b""
    assert status["state"] == "cold" and status["queue_depth"] == 0

    def echo(child: Any, _deadline: float) -> str:
        assert child.process.stdin is not None and child.process.stdout is not None
        child.process.stdin.write(b"ping\n")
        child.process.stdin.flush()
        return child.process.stdout.readline().decode("utf-8").strip()

    try:
        first = resident.use("k1", [sys.executable, "-c", worker_script], None, time.monotonic() + 5.0, echo)
        pid1 = resident.status()["pid"]
        assert pid1 is not None and first == f"{pid1}:ping"
        stale_gen = resident._generation

        # Negative control for the Lean idle-timer bug: an idle callback already waiting on self._lock
        # must observe that the generation advanced during reuse and leave the live child untouched.
        reused = threading.Event()
        timer_done = threading.Event()

        def slow_reuse(child: Any, deadline: float) -> str:
            reused.set()
            time.sleep(0.05)
            return echo(child, deadline)

        def stale_timer() -> None:
            reused.wait(timeout=2.0)
            resident._expire_idle(stale_gen)
            timer_done.set()

        t = threading.Thread(target=stale_timer)
        t.start()
        second = resident.use("k1", [sys.executable, "-c", worker_script], None, time.monotonic() + 5.0, slow_reuse)
        t.join(timeout=2.0)
        assert timer_done.is_set()
        assert second == f"{pid1}:ping"
        assert resident.status()["running"] and resident.status()["pid"] == pid1
        assert len(resident.status()["stderr_tail"]) <= 16

        # Key change retires the previous child and starts a new one.
        third = resident.use("k2", [sys.executable, "-c", worker_script], None, time.monotonic() + 5.0, echo)
        pid2 = resident.status()["pid"]
        assert pid2 is not None and pid2 != pid1 and third == f"{pid2}:ping"

        # Already-expired deadline fails before spawning or running exchange.
        with pytest.raises(TimeoutError):
            resident.use("k2", [sys.executable, "-c", worker_script], None, time.monotonic() - 0.01, echo)
    finally:
        resident.close()
    assert not resident.status()["running"]


def test_async_child_stream_terminate_and_process_table_extensions() -> None:
    async def exercise() -> None:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys, time; print('ready', flush=True); time.sleep(30)",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            lines: list[bytes] = []
            async for line in stream_async_process_lines(proc, deadline=time.monotonic() + 5.0, max_line_bytes=32):
                lines.append(line)
                break
            assert lines == [b"ready"]
            with pytest.raises(ValueError):
                await terminate_async_child(proc, pgid=os.getpgrp(), grace=0.2)
            rc = await terminate_async_child(proc, pgid=proc.pid, grace=0.5)
            assert rc in (-signal.SIGTERM, -signal.SIGKILL, 0)
            assert proc.returncode == rc
        finally:
            if proc.returncode is None:
                await terminate_async_child(proc, pgid=proc.pid, grace=0.5)

        too_long = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('a' * 100, flush=True)",
            stdout=asyncio.subprocess.PIPE, start_new_session=True,
        )
        try:
            with pytest.raises(ValueError, match="byte limit"):
                async for _ in stream_async_process_lines(too_long, max_line_bytes=16):
                    pass
        finally:
            await terminate_async_child(too_long, pgid=too_long.pid, grace=0.5)

    asyncio.run(exercise())

    seen_argv: list[list[str]] = []

    def fake_ps(argv: list[str]) -> ProcessResult:
        seen_argv.append(list(argv))
        return _proc(argv, stdout=b"10 1 /bin/anchor\n20 10 /bin/child\n30 20 /bin/grand\n")

    table = process_table(runner=fake_ps, all_users=True)
    assert seen_argv == [["/bin/ps", "-Ao", "pid=,ppid=,comm="]]
    assert descendants(10, table) == [(20, "child"), (30, "grand")]
    assert tree_descendants(10, table) == [(20, "child"), (30, "grand")]
    assert descendants(10, table, include_root=True) == [(10, "anchor"), (20, "child"), (30, "grand")]


# --- Cache, pool, and coalesced writer ---


def test_coalesced_writer_lazy_snapshot_wait_for_and_failed_drain() -> None:
    state = {"v": 0}
    snapshots = 0
    flushed: list[tuple[int, dict[str, int]]] = []

    def supplier() -> dict[str, int]:
        nonlocal snapshots
        snapshots += 1
        return dict(state)

    writer = CoalescedWriter(lambda ver, snap: flushed.append((ver, snap)), snapshot_fn=supplier, debounce_seconds=0.02)
    try:
        state["v"] = 1
        writer.mark_dirty(1)
        state["v"] = 2
        writer.mark_dirty(2)
        assert snapshots == 0  # Lazy writer did not start or copy eagerly on mutation.
        assert writer.start()
        assert writer.wait_for(2, timeout=2.0)
        assert flushed == [(2, {"v": 2})]
        assert snapshots == 1
        assert writer.drain(timeout=2.0) is True
    finally:
        writer.close(timeout=2.0)

    # Failed final flush reports False from drain() and exposes only exception type.
    failing = CoalescedWriter(
        lambda _ver, _snap: (_ for _ in ()).throw(OSError("secret/path failed")),
        snapshot_fn=lambda: {"x": 1},
        retry_seconds=0.05,
    )
    try:
        failing.mark_dirty(1)
        assert failing.drain(timeout=1.0) is False
        assert failing.last_error == "OSError"
        assert failing.stats()["last_error"] == "OSError"
    finally:
        with pytest.raises(OSError):
            failing.close(timeout=1.0)

    # Explicit synchronous mode never spawns a thread and persists inline.
    sync_out: list[tuple[int, Any]] = []
    sync_writer = CoalescedWriter(lambda ver, snap: sync_out.append((ver, snap)), snapshot_fn=lambda: {"s": 1}, sync_mode=True)
    assert sync_writer.start() is False
    sync_writer.mark_dirty(1)
    assert sync_out == [(1, {"s": 1})]
    assert sync_writer.wait_for(1, timeout=0.1) is True
    sync_writer.close()


def test_work_pool_try_submit_census_and_eviction_selector(tmp_path: Path) -> None:
    async def exercise() -> None:
        pool = WorkPool(max_workers=1, queue_capacity=0)
        started = threading.Event()
        release = threading.Event()

        def blocker() -> str:
            started.set()
            release.wait(timeout=2.0)
            return "done"

        task = asyncio.create_task(pool.try_submit(blocker, timeout=2.0))
        while not started.is_set():
            await asyncio.sleep(0.01)
        assert pool.active_count == 1 and pool.pending_count == 1
        with pytest.raises(PoolBusyError):
            await pool.try_submit(lambda: "nope", timeout=0.5)
        release.set()
        assert await task == "done"
        assert pool.active_count == 0 and pool.pending_count == 0
        pool.shutdown(wait=True)
        with pytest.raises(PoolClosedError):
            await pool.try_submit(lambda: "closed", timeout=0.5)

    asyncio.run(exercise())

    entries = [
        EvictionEntry(tmp_path / "busy", 500, last_used=1.0, evictable=False),
        EvictionEntry(tmp_path / "expired", 10, last_used=5.0, evictable=True),
        EvictionEntry(tmp_path / "old", 100, last_used=95.0, evictable=True),
        EvictionEntry(tmp_path / "new", 100, last_used=99.0, evictable=True),
    ]
    selected = select_evictions_under_budget(entries, max_bytes=600, max_age=20.0, now=100.0)
    assert [e.path.name for e in selected] == ["expired", "old"]


# --- Launchd and tmux ---


def test_launchd_reconcile_declared_service_and_retired_system_steps(tmp_path: Path) -> None:
    plist_dir = tmp_path / "agents"
    plist_dir.mkdir()
    spec = ServiceSpec(label="org.example.agent", program_arguments=["/usr/bin/true"], start_interval=60, run_at_load=False)
    profile = SimpleNamespace(
        services=[spec],
        enabled_modules=("mod",),
        service_modules={"org.example.agent": "mod"},
        service_retired_labels={"org.example.agent": ("org.example.legacy",)},
        state_dir=str(tmp_path),
        host=None,
    )
    loaded: set[str] = {"org.example.legacy"}
    (plist_dir / "org.example.legacy.plist").write_bytes(b"legacy")

    def fake_launchctl(argv: list[str]) -> ProcessResult:
        cmd, target = argv[1], argv[2]
        label = target.split("/", 2)[-1] if "/" in target else ""
        if cmd == "print":
            if label in loaded:
                return _proc(argv, 0, stdout=b"state = waiting\n")
            return _proc(argv, 3, stderr=b"Could not find service")
        if cmd == "bootout":
            loaded.discard(label)
            return _proc(argv, 0)
        if cmd == "bootstrap":
            loaded.add(Path(argv[3]).stem)
            return _proc(argv, 0)
        return _proc(argv, 0)

    target = DeclaredServiceTarget("org.example.agent", plist_dir=plist_dir)
    dry = reconcile_declared_service(profile, "apply", target, dry_run=True, runner=fake_launchctl)
    assert dry.status == "changed" and dry.retired == ("org.example.legacy",)
    assert "org.example.legacy" in loaded

    applied = reconcile_declared_service(profile, "apply", target, runner=fake_launchctl)
    assert applied.status == "changed" and applied.verified and applied.retired == ("org.example.legacy",)
    assert (plist_dir / "org.example.agent.plist").read_bytes() == render_plist_bytes(
        spec.model_copy(update={"plist_dir": str(plist_dir.resolve())})
    )
    assert reconcile_declared_service(profile, "verify", target, runner=fake_launchctl).status == "ok"

    retired = reconcile_declared_service(profile, "retire", target, runner=fake_launchctl)
    assert retired.status == "changed" and retired.verified
    assert not (plist_dir / "org.example.agent.plist").exists()

    # Disabled service refuses apply and only retires when allow_undeclared_retire is explicit.
    disabled_profile = SimpleNamespace(**{**profile.__dict__, "enabled_modules": ()})
    assert reconcile_declared_service(disabled_profile, "apply", target, runner=fake_launchctl).status == "disabled"
    assert reconcile_declared_service(disabled_profile, "retire", target, runner=fake_launchctl).status == "disabled"
    assert reconcile_declared_service(
        disabled_profile, "retire", DeclaredServiceTarget("org.example.agent", plist_dir=plist_dir, allow_undeclared_retire=True),
        runner=fake_launchctl,
    ).status == "ok"

    # Retired system daemon runbook distinguishes installed vs loaded-only and refuses uncertain probes.
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    (daemons / "org.example.old-disk.plist").write_bytes(b"plist")

    def sys_runner(argv: list[str]) -> ProcessResult:
        if argv[2] == "system/org.example.old-loaded":
            return _proc(argv, 0, stdout=b"pid = 99\n")
        return _proc(argv, 3, stderr=b"Could not find service")

    steps = retired_system_steps(
        ["org.example.current", "org.example.old-disk", "org.example.old-loaded", "org.example.old-disk"],
        current_label="org.example.current",
        daemon_dir=daemons,
        runner=sys_runner,
    )
    assert [s.argv for s in steps] == [
        ("/usr/bin/sudo", "/bin/launchctl", "bootout", "system/org.example.old-disk"),
        ("/usr/bin/sudo", "/bin/launchctl", "print", "system/org.example.old-disk"),
        ("/usr/bin/sudo", "/bin/rm", "-f", f"{daemons}/org.example.old-disk.plist"),
        ("/usr/bin/sudo", "/bin/launchctl", "bootout", "system/org.example.old-loaded"),
        ("/usr/bin/sudo", "/bin/launchctl", "print", "system/org.example.old-loaded"),
        ("/usr/bin/sudo", "/bin/rm", "-f", f"{daemons}/org.example.old-loaded.plist"),
    ]
    with pytest.raises(RuntimeError):
        retired_system_steps(
            ["org.example.old-loaded"],
            current_label="org.example.current",
            daemon_dir=daemons,
            runner=lambda argv: _proc(argv, None, timed_out=True),
        )


def test_tmux_socket_path_display_message_and_three_way_probe() -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> ProcessResult:
        calls.append(list(argv))
        return _proc(argv, 0, stdout=b"4242\n")

    path_target = TmuxTarget(socket_path="/tmp/isolated.sock", session="main")
    res = TmuxClient(path_target, runner=runner).display_message("#{session_name}")
    assert res.returncode == 0
    assert calls[-1] == ["tmux", "-S", "/tmp/isolated.sock", "display-message", "-p", "-t", "main:", "--", "#{session_name}"]

    alive = probe_server_pid(TmuxTarget(socket="sock", session="main"), runner=runner)
    assert alive.status == "alive" and alive.pid == 4242
    assert calls[-1] == ["tmux", "-L", "sock", "display-message", "-p", "--", "#{pid}"]

    bad_pid = TmuxClient(TmuxTarget(socket="sock"), runner=lambda argv: _proc(argv, 0, stdout=b"not-a-pid\n")).probe_server_pid()
    assert bad_pid.status == "alive" and bad_pid.pid is None
    absent = probe_server_pid(TmuxTarget(socket="sock"), runner=lambda argv: _proc(argv, 1, stderr=b"no server"))
    assert absent.status == "absent" and absent.pid is None
    timed = probe_server_pid(TmuxTarget(socket="sock"), runner=lambda argv: _proc(argv, None, timed_out=True))
    assert timed.status == "timeout" and timed.pid is None
