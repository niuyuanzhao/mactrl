import os
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


def _compile_anchor(source, binary):
    subprocess.run([*shlex.split(os.environ.get("CC", "cc")), "-std=c11", "-Wall", "-Wextra",
                    "-Werror", str(source), "-o", str(binary)], check=True, timeout=30)


@pytest.fixture(scope="module")
def anchor():
    scratch = Path(os.environ["CLAUDE_JOB_DIR"]) / "tmp" / "tcc_build" if "CLAUDE_JOB_DIR" in os.environ else None
    if scratch is not None:
        scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="anchor-", dir=scratch) as build:
        source = (Path(__file__).resolve().parents[2] / "native" / "tcc-anchor" / "tcc_anchor.c")
        binary = Path(build) / "tcc-anchor"
        _compile_anchor(source, binary)
        yield binary


@pytest.mark.parametrize("code", [0, 17])
def test_once_preserves_status_and_literal_argv(anchor, code):
    literal = "two words; $(not-a-command) *"
    child = "import sys; print(sys.argv[1]); sys.exit(int(sys.argv[2]))"
    result = subprocess.run([anchor, "--once", "--", sys.executable, "-c", child, literal, str(code)],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == code
    assert result.stdout == f"{literal}\n"


@pytest.mark.parametrize("args", [
    ["--once"], ["--"], ["--pre"], ["/usr/bin/true"], ["--bogus"],
    ["--pre", "true", "--once"],
])
def test_rejects_malformed_invocations(anchor, args):
    result = subprocess.run([anchor, *args], capture_output=True, timeout=5)
    assert result.returncode == 2
    assert b"Usage:" in result.stderr


@pytest.mark.parametrize("flags", [
    ["--once", "--pre", "true"],
    ["--pre", "true", "--once"],
    ["--pre", "true", "--once", "--pre", "true"],
    ["--once", "--once"],
])
def test_accepts_once_in_any_flag_order_before_separator(anchor, flags):
    result = subprocess.run([anchor, *flags, "--", "/bin/sh", "-c", "exit 7"], capture_output=True, timeout=5)
    assert result.returncode == 7


def test_default_stop_grace_is_ten_seconds():
    source = (Path(__file__).resolve().parents[2] / "native" / "tcc-anchor" / "tcc_anchor.c").read_text()
    assert "#define STOP_GRACE 10" in source


def test_pre_commands_run_in_order_before_the_command(anchor, tmp_path):
    order = tmp_path / "order"
    result = subprocess.run([anchor, "--once", "--pre", f"echo pre1 >> '{order}'", "--pre", f"echo pre2 >> '{order}'",
                             "--", "/bin/sh", "-c", f"echo cmd >> '{order}'"], capture_output=True, timeout=5)
    assert result.returncode == 0
    assert order.read_text().split() == ["pre1", "pre2", "cmd"]


def test_failing_pre_command_is_logged_and_not_fatal(anchor, tmp_path):
    marker = tmp_path / "ran"
    result = subprocess.run([anchor, "--pre", "exit 9", "--once", "--", "/bin/sh", "-c", f": > '{marker}'"],
                            capture_output=True, timeout=5)
    assert result.returncode == 0 and marker.exists()
    assert b"pre[0] exited with status 9" in result.stderr


def test_pre_without_command_keeps_idle_anchor_alive(anchor, tmp_path):
    marker = tmp_path / "pre"
    proc = subprocess.Popen([anchor, "--pre", f": > '{marker}'"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5
        while not marker.exists():
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.02)
        time.sleep(0.2)
        assert proc.poll() is None
        proc.terminate()
        assert proc.wait(timeout=2) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stderr is not None:
            proc.stderr.close()


def test_pre_runs_once_across_hup_restarts(anchor, tmp_path):
    log = tmp_path / "worker.log"
    count = tmp_path / "pre-count"
    proc = subprocess.Popen([anchor, "--pre", f"echo x >> '{count}'", "--", sys.executable, "-c", _WORKER, str(log),
                             "graceful"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _wait_records(log, 1, proc)
        proc.send_signal(signal.SIGHUP)
        _wait_records(log, 2, proc)
        assert count.read_text().split() == ["x"]
    finally:
        proc.terminate()
        proc.wait(timeout=5)
        if proc.stderr is not None:
            proc.stderr.close()


def test_stop_during_pre_reaps_it_and_exits_cleanly(anchor, tmp_path):
    started = tmp_path / "pre.pid"
    proc = subprocess.Popen([anchor, "--pre", f"echo $$ > '{started}'; exec sleep 30", "--", "/usr/bin/true"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    pre_pid = None
    try:
        deadline = time.monotonic() + 5
        while not (started.exists() and started.read_text().strip()):
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.02)
        pre_pid = int(started.read_text())
        proc.terminate()
        assert proc.wait(timeout=5) == 0
        with pytest.raises(ProcessLookupError):
            os.kill(pre_pid, 0)
    finally:
        if pre_pid is not None:
            try:
                os.kill(pre_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stderr is not None:
            proc.stderr.close()


_WORKER = """
import os, signal, sys, time
from pathlib import Path

log = Path(sys.argv[1])
mode = sys.argv[2]

def stop(signum, frame):
    log.with_suffix('.stopped').write_text(str(os.getpid()))
    sys.exit(0)

signal.signal(signal.SIGTERM, signal.SIG_IGN if mode == 'ignore' else stop)
with log.open('a') as file:
    print(os.getpid(), os.getppid(), file=file)
if mode == 'crash':
    sys.exit(3)
if mode == 'controlled-exit':
    while not log.with_suffix('.exit').exists():
        time.sleep(0.01)
    sys.exit(17)
while True:
    signal.pause()
"""


def _records(log):
    try:
        text = log.read_text()
    except FileNotFoundError:
        return []
    return [tuple(map(int, line.split())) for line in text.splitlines(keepends=True) if line.endswith("\n")]


def _wait_records(log, count, proc):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        rows = _records(log)
        if len(rows) >= count:
            return rows
        assert proc.poll() is None, f"Anchor exited with {proc.returncode}"
        time.sleep(0.02)
    pytest.fail(f"Expected {count} worker starts, got {_records(log)}")


def _wait_stderr_lines(pipe, count, timeout=5):
    assert pipe is not None
    deadline = time.monotonic() + timeout
    data = b""
    while data.count(b"\n") < count:
        ready, _, _ = select.select([pipe], [], [], max(0, deadline - time.monotonic()))
        assert ready, f"Timed out waiting for stderr lines: {data!r}"
        chunk = os.read(pipe.fileno(), 4096)
        assert chunk, f"Unexpected EOF on stderr: {data!r}"
        data += chunk
    return data.splitlines()[:count]


@contextmanager
def _running(anchor, log, mode, *, once=False):
    options = ["--once"] if once else []
    proc = subprocess.Popen([anchor, *options, "--", sys.executable, "-c", _WORKER, str(log), mode],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        yield proc
    finally:
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            for pid, parent in _records(log):
                try:
                    if parent == proc.pid and os.getpgid(pid) == pid:
                        os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
            proc.kill()
            proc.communicate(timeout=5)
            pytest.fail("Anchor did not terminate within the cleanup deadline")


def test_hup_replaces_only_the_worker(anchor, tmp_path):
    log = tmp_path / "worker.log"
    with _running(anchor, log, "graceful") as proc:
        anchor_pid = proc.pid
        [(before, parent)] = _wait_records(log, 1, proc)
        assert parent == anchor_pid
        proc.send_signal(signal.SIGHUP)
        [_, (after, parent)] = _wait_records(log, 2, proc)
        assert parent == anchor_pid == proc.pid and proc.poll() is None
        assert after != before
        with pytest.raises(ProcessLookupError):
            os.kill(before, 0)


def test_once_ignores_hup_until_same_worker_exits(anchor, tmp_path):
    log = tmp_path / "worker.log"
    with _running(anchor, log, "controlled-exit", once=True) as proc:
        [(worker, parent)] = _wait_records(log, 1, proc)
        proc.send_signal(signal.SIGHUP)
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=0.2)
        assert os.getpgid(worker) == worker
        assert not log.with_suffix(".stopped").exists()
        log.with_suffix(".exit").touch()
        assert proc.wait(timeout=5) == 17
        assert _records(log) == [(worker, parent)]


@pytest.fixture
def one_signal_per_wake_anchor(tmp_path):
    # macOS may deliver both handlers before pselect returns. Exercise the
    # other valid ordering while keeping actual TERM blocked and pending.
    source = (Path(__file__).resolve().parents[2] / "native" / "tcc-anchor" / "tcc_anchor.c")
    code = source.read_text()
    needle = "if (pselect(0, NULL, NULL, NULL, timeout, &wait_mask)"
    assert code.count(needle) == 1
    code = code.replace(needle, "sigset_t hup_first = wait_mask;\n"
                        "    sigaddset(&hup_first, SIGTERM);\n"
                        "    if (pselect(0, NULL, NULL, NULL, timeout, &hup_first)")
    fixture = tmp_path / source.name
    fixture.write_text(code)
    binary = tmp_path / "tcc-anchor"
    _compile_anchor(fixture, binary)
    return binary


@pytest.mark.parametrize("once", [False, True])
@pytest.mark.parametrize("anchor_fixture", ["anchor", "one_signal_per_wake_anchor"])
def test_pending_stop_wins_over_hup(request, anchor_fixture, tmp_path, once):
    log = tmp_path / "worker.log"
    with _running(request.getfixturevalue(anchor_fixture), log, "controlled-exit", once=once) as proc:
        [(worker, parent)] = _wait_records(log, 1, proc)
        proc.send_signal(signal.SIGSTOP)
        deadline = time.monotonic() + 2
        try:
            while True:
                pid, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
                if pid:
                    assert os.WIFSTOPPED(status)
                    break
                assert time.monotonic() < deadline, "Anchor did not stop"
                time.sleep(0.01)
            # Finish the worker while the anchor is stopped, so the wakeup has
            # both control signals pending and no live worker to delay the decision.
            log.with_suffix(".exit").touch()
            while True:
                state = subprocess.check_output(
                    ["/bin/ps", "-o", "stat=", "-p", str(worker)], timeout=1,
                ).strip()
                if state.startswith(b"Z"):
                    break
                assert time.monotonic() < deadline, "Worker did not exit before anchor resumed"
                time.sleep(0.01)
            proc.send_signal(signal.SIGHUP)
            proc.send_signal(signal.SIGTERM)
        finally:
            proc.send_signal(signal.SIGCONT)
        assert proc.wait(timeout=5) == 0
        assert _records(log) == [(worker, parent)]


@pytest.mark.parametrize("mode,once,sig", [
    ("graceful", False, signal.SIGTERM), ("ignore", False, signal.SIGTERM),
    ("graceful", True, signal.SIGTERM), ("graceful", False, signal.SIGINT),
])
def test_shutdown_reaps_worker_and_exits_cleanly(anchor, tmp_path, mode, once, sig):
    log = tmp_path / "worker.log"
    with _running(anchor, log, mode, once=once) as proc:
        [(worker, parent)] = _wait_records(log, 1, proc)
        assert parent == proc.pid and os.getpgid(worker) == worker
        proc.send_signal(sig)
        assert proc.wait(timeout=15) == 0
        with pytest.raises(ProcessLookupError):
            os.kill(worker, 0)
        if mode == "graceful":
            assert int(log.with_suffix(".stopped").read_text()) == worker
        else:
            assert not log.with_suffix(".stopped").exists()


def test_crash_backoff_and_interruptible_wait(anchor, tmp_path):
    log = tmp_path / "worker.log"
    with _running(anchor, log, "crash") as proc:
        first, second = _wait_stderr_lines(proc.stderr, 2)
        assert b"status 3; retrying in 1s" in first
        assert b"status 3; retrying in 2s" in second
        rows = _wait_records(log, 2, proc)
        assert len({pid for pid, _ in rows}) == 2
        started = time.monotonic()
        proc.terminate()
        assert proc.wait(timeout=1) == 0
        assert time.monotonic() - started < 1


def test_idle_anchor_stays_alive_until_signaled(anchor):
    proc = subprocess.Popen([anchor], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        time.sleep(0.25)
        assert proc.poll() is None
        proc.terminate()
        assert proc.wait(timeout=2) == 0
        assert proc.stderr is not None and proc.stderr.read() == b""
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stderr is not None:
            proc.stderr.close()


@pytest.mark.parametrize("graceful", [False, True])
def test_shutdown_clears_worker_process_group(anchor, tmp_path, graceful):
    log = tmp_path / "group.log"
    script = """
import os, signal, sys, time
from pathlib import Path

log = Path(sys.argv[1])
leader = os.getpid()
reader, writer = os.pipe()
if os.fork() == 0:
    os.close(writer)

    def stop(signum, frame):
        assert os.read(reader, 1) == b''  # The leader has closed its last writer.
        time.sleep(0.25)
        log.with_suffix('.clean').write_text(str(os.getpid()))
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop if sys.argv[2] == 'True' else signal.SIG_IGN)
    with log.open('a') as file:
        print(leader, os.getpid(), file=file)
else:
    os.close(reader)
signal.pause()
"""
    proc = subprocess.Popen([anchor, "--", sys.executable, "-c", script, str(log), str(graceful)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    pids = []
    try:
        pids = _wait_records(log, 1, proc)
        worker, grandchild = pids[0]
        assert os.getpgid(grandchild) == worker
        proc.terminate()
        assert proc.wait(timeout=15) == 0
        marker = log.with_suffix(".clean")
        if graceful:
            assert marker.read_text() == str(grandchild)
        else:
            assert not marker.exists()
        with pytest.raises(ProcessLookupError):
            os.kill(worker, 0)
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, f"Grandchild {grandchild} survived process-group SIGKILL"
            time.sleep(0.01)
    finally:
        for worker, grandchild in pids:
            for pid in (grandchild, worker):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stderr is not None:
            proc.stderr.close()
