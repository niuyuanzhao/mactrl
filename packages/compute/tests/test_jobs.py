"""Compute job recovery, lifetime precedence, and Lean's two independent passes."""

import asyncio
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from mpcore.process import ProcessResult
from mpcompute.lean import LeanSnippetVerifier
from mpcompute.library import ComputeLibrary
from mpcompute.operations import COMPUTE_OPERATIONS
from mpcompute.service import ComputeService


def test_startup_fails_orphan_queued_and_running_jobs(tmp_path: Path) -> None:
    storage = ComputeLibrary(tmp_path)
    storage.close()
    now = time.time()
    with sqlite3.connect(tmp_path / "compute.sqlite3") as conn:
        conn.executemany(
            "INSERT INTO jobs (job_id, operation, engine, status, phase, request_json, created_at, updated_at) "
            "VALUES (?, 'compute_eval', 'python', ?, 'executing', '{}', ?, ?)",
            [(f"cjob_{status}", status, now, now) for status in ("queued", "running", "completed")],
        )
    service = ComputeService(root=tmp_path)
    try:
        assert service.jobs.list() == []
        assert len(service.jobs.list("failed")) == 2
        for status in ("queued", "running"):
            job = service.jobs.status(f"cjob_{status}")
            assert job["job_status"] == "failed" and not job["running"]
            assert job["error"] == "Workspace restarted before compute job finished"
            assert job["finished_at"] >= now
        assert service.jobs.status("cjob_completed")["job_status"] == "completed"
    finally:
        service.close()


@pytest.mark.parametrize("budget", [None, 900.0])
def test_lean_pass_two_receives_the_full_budget_and_keeps_proof_status(tmp_path: Path, budget: float | None) -> None:
    service = ComputeService(root=tmp_path)
    timeouts = []

    def fake_runner(argv, *, timeout, **kwargs):
        if argv[-1] == "--version":
            return ProcessResult(argv=argv, returncode=0, stdout=b"Lean test", stderr=b"", timed_out=False, duration_ms=0)
        timeouts.append(timeout)
        if len(timeouts) == 1:
            time.sleep(0.03)
        return ProcessResult(argv=argv, returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0)

    verifier = LeanSnippetVerifier(tmp_path / "lean", executable="/bin/sh", runner=fake_runner)
    service._lean.close()
    service._lean = verifier

    async def exercise() -> None:
        async with service.jobs.subscribe() as watch:
            res = await COMPUTE_OPERATIONS["lean_verify"].invoke(service, {
                "code": "theorem t : True := trivial", "max_runtime_s": budget, "wait_s": 5,
            })
            assert res["status"] == "unchecked" and res["job_status"] == "failed" and not res["running"]
            assert timeouts == [budget, budget]
            phases = set()
            while True:
                frame = await watch.get(timeout=2)
                if frame.event == "compute_job":
                    phases.add(frame.data["phase"])
                    if not frame.data["running"]:
                        break
            assert {"pass1_compile", "pass2_axiom_audit"} <= phases

    try:
        asyncio.run(exercise())
    finally:
        service.close()


def test_max_runtime_overrides_legacy_timeout(tmp_path: Path) -> None:
    service = ComputeService(root=tmp_path)

    async def exercise() -> None:
        assert (await COMPUTE_OPERATIONS["quick"].invoke(service, {"expr": "2+2"}))["job_status"] == "completed"
        code = "import time\ntime.sleep(0.1)\nresult = 6"
        op = COMPUTE_OPERATIONS["eval"]
        passed = await op.invoke(service, {"code": code, "timeout_s": 0.01, "max_runtime_s": 3, "save_plots": False})
        assert passed["job_status"] == "completed" and passed["normalized"] == "6"
        stopped = await op.invoke(service, {"code": code, "timeout_s": 0.02, "save_plots": False})
        assert stopped["job_status"] == "failed" and "timed out" in stopped["runs"][0]["error"]

    try:
        asyncio.run(exercise())
    finally:
        service.close()



def test_second_manager_does_not_fail_jobs_owned_by_live_executor(tmp_path: Path) -> None:
    first = ComputeService(root=tmp_path)
    entered = threading.Event()
    released = threading.Event()

    def run() -> dict:
        entered.set()
        assert released.wait(5)
        return {"ok": True, "normalized": "42"}

    stored, done = first.jobs.submit("compute_eval", "python", {}, None, run)
    try:
        assert entered.wait(5)
        second = ComputeService(root=tmp_path)
        try:
            record = second.library.job_history(job_id=stored["job_id"])[0]
            assert record["job_status"] == "running"
            assert not second.library.job_history(status="failed")
        finally:
            second.close()
        released.set()
        assert done.result(timeout=3)["job_status"] == "completed"
    finally:
        released.set()
        first.close()


def test_queued_cancellation_does_not_leave_executor_tombstones(tmp_path: Path) -> None:
    svc = ComputeService(root=tmp_path)
    running = threading.Event()
    released = threading.Event()

    def hold() -> dict:
        running.set()
        assert released.wait(10)
        return {"ok": True}

    _, first = svc.jobs.submit("compute_eval", "python", {}, None, hold)
    try:
        assert running.wait(5)
        for _ in range(40):
            row, done = svc.jobs.submit("compute_eval", "python", {}, None, lambda: pytest.fail("Canceled job ran"))
            assert svc.jobs.cancel(row["job_id"], "test queue removal")["job_status"] == "canceled"
            assert done.done()
        # Only executor slots are submitted to the stdlib pool; canceled requests never enter its internal queue.
        assert svc.jobs._pools["python"]._work_queue.empty()
        released.set()
        assert first.result(timeout=3)["job_status"] == "completed"
    finally:
        released.set()
        svc.close()
