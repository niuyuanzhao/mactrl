"""Wave 8 C9 and shared queue mechanics: bounded batch delivery, periodic jobs, malloc_trim and sweeping."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from mpgateway.hygiene import DataDirSweeper, LogTrimRule, MallocTrimMiddleware, PeriodicJob, scrub_secret_assignments
from mpgateway.telemetry import BoundedTelemetrySink

_QUEUE_KEYS = {"state", "queued", "in_flight", "outstanding", "retained_bytes", "max_items", "max_bytes",
               "batch_size", "high_items", "high_bytes", "last_error", "counts", "durable"}


def _sink(callback: Any, **kwargs: Any) -> BoundedTelemetrySink[str]:
    return BoundedTelemetrySink(batch_callback=callback, retain_delivered=False, dedupe=False,
                                size_of=len, key_of=str, **kwargs)


def test_batch_queue_retries_with_backoff_then_writes() -> None:
    attempts: list[list[str]] = []

    def flaky(batch: list[str]) -> None:
        attempts.append(batch)
        if len(attempts) < 3:
            raise ConnectionError("transient")

    queue = _sink(flaky, max_retries=3, retry_delay=0.01)
    assert queue.enqueue("row-1")
    queue.flush(timeout=5)
    view = queue.queue_view()
    assert set(view) == _QUEUE_KEYS and view["durable"] is False
    assert view["counts"]["written"] == 1 and view["counts"]["retries"] == 2 and view["counts"]["write_failures"] == 2
    assert view["last_error"] is None and view["outstanding"] == 0 and view["retained_bytes"] == 0
    assert queue.close(1)


def test_batch_queue_exhausted_retries_drop_and_report() -> None:
    queue = _sink(lambda batch: (_ for _ in ()).throw(TimeoutError()), max_retries=1, retry_delay=0.0)
    assert queue.enqueue("row")
    with pytest.raises(RuntimeError):
        queue.flush(timeout=5)
    counts = queue.queue_view()["counts"]
    assert counts["retry_exhausted"] == 1 and counts["dropped"] == 1 and queue.queue_view()["last_error"] == "TimeoutError"


def test_batch_queue_flush_interval_coalesces_and_close_deadline_drops() -> None:
    batches: list[list[str]] = []
    queue = _sink(batches.append, batch_size=3, flush_interval=0.2)
    for item in ("a", "b", "c"):
        assert queue.enqueue(item)
    queue.flush(timeout=5)
    assert batches == [["a", "b", "c"]]
    gate = threading.Event()
    blocked = _sink(lambda batch: gate.wait(5), batch_size=1)
    assert blocked.enqueue("x") and blocked.enqueue("y")
    started = time.monotonic()
    assert blocked.close(0.2) is False
    assert time.monotonic() - started < 2
    gate.set()
    deadline = time.monotonic() + 2
    while blocked.queue_view()["state"] != "stopped" and time.monotonic() < deadline:
        time.sleep(0.01)
    counts = blocked.queue_view()["counts"]
    assert counts.get("shutdown_expired", 0) == 1 and not blocked.enqueue("late")
    assert blocked.queue_view()["counts"]["closed"] == 1


def test_batch_queue_overflow_counts_without_blocking_producer() -> None:
    gate = threading.Event()
    queue = _sink(lambda batch: gate.wait(5), max_items=1, batch_size=1)
    assert queue.enqueue("held")
    started = time.monotonic()
    assert not queue.enqueue("overflow")
    assert time.monotonic() - started < 0.5
    assert queue.queue_view()["counts"]["overflow"] == 1
    gate.set()
    queue.flush(timeout=5)
    assert queue.enqueue("after") and queue.close(1)


def test_periodic_job_survives_failures_honours_override_and_stops() -> None:
    calls: list[float] = []
    ready = threading.Event()

    def work() -> float | None:
        calls.append(time.monotonic())
        if len(calls) == 1:
            raise OSError("first run fails")
        if len(calls) >= 3:
            ready.set()
        return 0.01

    job = PeriodicJob("probe", work, interval_s=0.01)
    assert job.start()
    assert ready.wait(2)
    assert job.stop(2) is True
    status = job.status()
    assert status["failures"] == 1 and status["runs"] >= 3 and status["state"] == "stopped"
    assert job.start() is False
    paused = threading.Event()
    gated = PeriodicJob("paused", lambda: paused.set(), interval_s=0.01, paused=lambda: True, pause_poll_s=0.01)
    gated.start()
    time.sleep(0.1)
    assert not paused.is_set() and gated.stop(1)
    with pytest.raises(ValueError):
        PeriodicJob("", lambda: None, interval_s=1)


def _trim_app(middleware_kwargs: dict[str, Any]) -> tuple[FastAPI, MallocTrimMiddleware]:
    app = FastAPI()

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def body():
            yield b"one"
            await asyncio.sleep(0.01)
            yield b"two"

        return StreamingResponse(body())

    @app.get("/json")
    async def json_reply() -> dict[str, int]:
        return {"ok": 1}

    middleware = MallocTrimMiddleware(app, **middleware_kwargs)
    return middleware, middleware  # type: ignore[return-value]


def test_malloc_trim_runs_after_complete_delivery_off_loop() -> None:
    events: list[tuple[str, int]] = []
    loop_thread = threading.get_ident()

    def trim() -> None:
        events.append(("trim", threading.get_ident()))

    app, middleware = _trim_app({"enabled": True, "trim": trim})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://w") as client:
            assert (await client.get("/stream")).content == b"onetwo"
            assert (await client.get("/json")).json() == {"ok": 1}

    asyncio.run(run())
    assert len(events) == 2 and all(thread != loop_thread for _, thread in events)
    assert middleware.status() == {"enabled": True, "trims": 2, "skipped": 0, "failures": 0}


def test_malloc_trim_rate_limit_and_disable_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    app, middleware = _trim_app({"enabled": True, "trim": lambda: calls.append(1), "min_interval_s": 60})

    async def run(target: Any) -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=target), base_url="http://w") as client:
            for _ in range(3):
                await client.get("/json")

    asyncio.run(run(app))
    assert calls == [1] and middleware.skipped == 2
    monkeypatch.setenv("MPGATEWAY_MALLOC_TRIM", "0")
    disabled, off = _trim_app({"trim": lambda: calls.append(2)})
    asyncio.run(run(disabled))
    assert calls == [1] and off.enabled is False
    monkeypatch.delenv("MPGATEWAY_MALLOC_TRIM")
    if not (os.uname().sysname == "Linux"):
        _, native = _trim_app({})
        assert native.enabled is False, "malloc_trim must stay disabled off glibc"


def test_sweeper_removes_only_stale_matching_regular_files(tmp_path: Path) -> None:
    now = time.time()
    old = tmp_path / "last_stream_failed_a.body.json"
    young = tmp_path / "last_stream_failed_b.body.json"
    other = tmp_path / "keep.json"
    for path in (old, young, other):
        path.write_text("x" * 10)
    os.utime(old, (now - 10 * 86400, now - 10 * 86400))
    os.utime(other, (now - 10 * 86400, now - 10 * 86400))
    target = tmp_path / "target.txt"
    target.write_text("t")
    link = tmp_path / "last_stream_failed_link"
    link.symlink_to(target)
    os.utime(link, (now - 10 * 86400, now - 10 * 86400), follow_symlinks=False)
    sweeper = DataDirSweeper(tmp_path, patterns=("last_stream_failed_*",), max_age_s=7 * 86400, clock=lambda: now)
    result = sweeper.sweep()
    assert result.files == 1 and result.bytes == 10
    assert not old.exists() and young.exists() and other.exists() and link.is_symlink() and target.exists()
    for bad in ("../escape*", "sub/dir*", ".."):
        with pytest.raises(ValueError):
            DataDirSweeper(tmp_path, patterns=(bad,))
    with pytest.raises(ValueError):
        DataDirSweeper(tmp_path, log_rules=(LogTrimRule("../outside.jsonl", 10, 1),))


def test_log_trim_masks_credentials_keeps_tail_and_skips_unchanged(tmp_path: Path) -> None:
    log = tmp_path / ".yolonot" / "decisions.jsonl"
    log.parent.mkdir()
    lines = [f'{{"n":{i},"command":"echo ok"}}\n'.encode() for i in range(20)]
    lines.append(b'{"command":"export SSHPW=\'hunter22\' && run"}\n')
    log.write_bytes(b"".join(lines))
    sweeper = DataDirSweeper(tmp_path, log_rules=(LogTrimRule(".yolonot/decisions.jsonl", max_bytes=100, keep_lines=5),))
    result = sweeper.sweep()
    kept = log.read_bytes().splitlines()
    assert result.files == 1 and len(kept) == 5 and b"hunter22" not in log.read_bytes()
    assert b"SSHPW='***'" in kept[-1]
    before = log.stat().st_mtime_ns
    time.sleep(0.01)
    assert sweeper.sweep().files == 0 and log.stat().st_mtime_ns == before
    assert scrub_secret_assignments(b'{"password": "kept-json"}') == b'{"password": "kept-json"}'
    assert scrub_secret_assignments(b"API_KEY=abcdef") == b"API_KEY=***"
