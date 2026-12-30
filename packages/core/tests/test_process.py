"""Cancellation, streaming, and independent runtime observation for process owners."""

from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time

import pytest

from mpcore.process import ProcessCanceledError, ResidentProcess, run_argv


def test_resident_status_and_canceled_waiter_do_not_wait_for_exchange() -> None:
    cancel = threading.Event()
    output = threading.Event()
    resident = ResidentProcess()
    argv = [sys.executable, "-c", "import time; print('started', flush=True, file=__import__('sys').stderr); time.sleep(90)"]

    def exchange(child, deadline):
        while not cancel.wait(0.02):
            child.check_canceled()
        child.check_canceled()

    with ThreadPoolExecutor(2) as pool:
        work = pool.submit(resident.use, "worker", argv, None, float("inf"), exchange,
                           cancel_event=cancel, on_output=lambda _: output.set(), job_id="job", phase="compiling")
        try:
            assert output.wait(5)
            status = pool.submit(resident.status).result(timeout=0.25)
            assert status["running"] and status["state"] == "busy"
            assert status["active_job_id"] == "job" and status["phase"] == "compiling"
            with pytest.raises(TimeoutError, match="ownership"):
                resident.use("worker", argv, None, time.monotonic() + 0.02, exchange)
            assert resident.status()["pid"] == status["pid"] and not work.done()
        finally:
            cancel.set()
            try:
                with pytest.raises(ProcessCanceledError):
                    work.result(timeout=3)
            finally:
                resident.close()
        assert resident.status()["state"] == "cold"


def test_run_argv_emits_both_streams_and_cancels_without_a_deadline() -> None:
    cancel, output = threading.Event(), threading.Event()
    chunks = []

    def consume(text: str) -> None:
        chunks.append(text)
        if all(value in "".join(chunks) for value in ("out", "err")):
            output.set()

    script = "import os, time; os.write(1, b'out'); os.write(2, b'err'); time.sleep(90)"
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(run_argv, [sys.executable, "-c", script], timeout=None, on_output=consume, cancel_event=cancel)
        try:
            assert output.wait(5) and not work.done()
        finally:
            cancel.set()
        result = work.result(timeout=3)
    assert result.canceled and not result.timed_out and result.returncode is None
    assert result.stdout == b"out" and result.stderr == b"err"


def test_unbounded_run_reaps_a_dead_leader_with_inherited_output_pipes() -> None:
    cancel = threading.Event()
    script = ("import os, sys, subprocess; "
              "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)']); "
              "os.write(2, b'crash'); os._exit(7)")
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(run_argv, [sys.executable, "-c", script], timeout=None, cancel_event=cancel)
        try:
            result = work.result(timeout=5)
        finally:
            cancel.set()
    assert result.returncode == 7 and result.stderr == b"crash" and not result.canceled



def test_resident_cancel_interrupts_a_codec_blocked_in_readline() -> None:
    resident = ResidentProcess()
    started, cancel = threading.Event(), threading.Event()
    argv = [sys.executable, "-c", "import time; time.sleep(90)"]

    def exchange(child, deadline):
        started.set()
        return child.process.stdout.readline()

    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(resident.use, "blocked", argv, None, float("inf"), exchange, cancel_event=cancel)
        try:
            assert started.wait(5)
        finally:
            cancel.set()
        try:
            with pytest.raises(ProcessCanceledError):
                work.result(timeout=3)
        finally:
            resident.close()
    assert not resident.status()["running"]
