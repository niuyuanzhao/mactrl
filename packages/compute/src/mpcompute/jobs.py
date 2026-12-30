"""Background compute lifecycle; request waits never own the execution lifetime."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
import logging
import math
import sys
import secrets
import threading
import time
from typing import Any
from weakref import WeakSet

from mpcore.process import ProcessCanceledError, ProcessResult, run_argv
from mpcore.watch import WatchHub, WatchSubscription

from .library import ComputeLibrary

ACTIVE = frozenset({"queued", "running"})
_TERMINAL = frozenset({"completed", "failed", "canceled"})
_MAX_PENDING = 32
_WORKERS = {"octave": 2}
_MAX_TAIL = 16_000
_HINT = ("Call compute_job_wait(job_id=...) or compute_job_status(job_id=...) to continue, "
         "or compute_job_cancel(job_id=...) to stop.")
_LOG = logging.getLogger(__name__)


def wait_window(value: float) -> float:
    """Normalize a finite client wait, independently of the job runtime."""
    if not math.isfinite(value):
        raise ValueError("wait_s must be finite")
    return min(45.0, max(0.0, value))


@dataclass
class JobContext:
    """The current job's cooperative controls, available only on its executor thread."""

    job_id: str
    cancel_event: threading.Event
    on_output: Callable[[str], None]
    on_phase: Callable[[str], None]
    on_state: Callable[[], None]
    deadline: float | None

    def budget(self, default: float | None, *, independent: bool = False) -> float | None:
        """Use the remaining job lifetime unless the current operation has independent passes."""
        if self.cancel_event.is_set():
            raise ProcessCanceledError("Compute job canceled")
        if independent or self.deadline is None:
            return default
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Compute job exceeded its execution lifetime")
        return min(left, default) if default is not None else left


current_job: ContextVar[JobContext | None] = ContextVar("compute_job", default=None)


class ProcessActivity:
    """Track independent foreground children using the shared subprocess runner."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[object, dict[str, Any]] = {}

    def run(self, runner: Callable[..., ProcessResult], argv: list[str], *, timeout: float | None,
            independent: bool = False, **kwargs: Any) -> ProcessResult:
        """Run one tracked process, forwarding its PID, output, and explicit cancel event."""
        job = current_job.get()
        key = object()
        with self._lock:
            self._active[key] = dict(pid=None, started=time.monotonic(), active_job_id=job.job_id if job else None)

        def started(pid: int) -> None:
            with self._lock:
                self._active[key]["pid"] = pid
            if job is not None:
                job.on_state()

        try:
            if job is not None:
                timeout = job.budget(timeout, independent=independent)
                kwargs.update(cancel_event=job.cancel_event, on_output=job.on_output)
            if runner is run_argv or job is not None:
                kwargs["on_start"] = started
            return runner(argv, timeout=timeout, **kwargs)
        finally:
            with self._lock:
                self._active.pop(key, None)
            if job is not None:
                job.on_state()

    def status(self) -> dict[str, Any]:
        """Return active subprocess count, PIDs and job IDs without waiting for an exchange."""
        with self._lock:
            active = [dict(item) for item in self._active.values()]
        first = active[0] if active else {}
        pid = first.get("pid")
        elapsed = int((time.monotonic() - first["started"]) * 1000) if active else 0
        return dict(state=("busy" if pid is not None else "starting") if active else "cold", pid=pid,
                    running=bool(active), alive=pid is not None, active_count=len(active),
                    active_job_id=first.get("active_job_id"), active_job_ids=[a["active_job_id"] for a in active],
                    processes=active, pids=[a["pid"] for a in active if a["pid"] is not None],
                    phase=None, elapsed_ms=elapsed, queue_depth=0)


@dataclass
class _Job:
    row: dict[str, Any]
    cancel: threading.Event = field(default_factory=threading.Event)
    done: Future[dict[str, Any]] = field(default_factory=Future)
    task: Future[None] | None = None
    invocation: tuple[float | None, Callable[[], dict[str, Any]]] | None = None
    waiters: dict[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    last_activity: float = field(default_factory=time.time)
    output_bytes: int = 0
    last_output_at: float | None = None
    process_health: dict[str, Any] = field(default_factory=dict)
    last_event: float = 0
    started: float | None = None


class ComputeJobManager:
    """Serialize queued/running/terminal transitions and isolate compute from the request pool."""

    def __init__(self, library: ComputeLibrary, runtime: Callable[[], dict[str, dict[str, Any]]]) -> None:
        self._library, self._runtime = library, runtime
        self._lock = threading.RLock()
        self._submit_lock = threading.Lock()
        self._active: dict[str, _Job] = {}
        self._pools: dict[str, ThreadPoolExecutor] = {}
        self._closed = threading.Event()
        self._sampler: threading.Thread | None = None
        self._samples: dict[int, dict[str, Any]] = {}
        self._engine_keys: dict[str, tuple] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscriptions: WeakSet[WatchSubscription] = WeakSet()
        self._frames: deque[tuple[str, dict[str, Any]]] = deque(maxlen=256)
        self._drain_pending = False
        self._hub = WatchHub(snapshot_fn=self.snapshot)
        self._owner = secrets.token_hex(12)
        self._leases = ExitStack()
        self._lease_held = False
        library.recover_jobs()

    def bind_loop(self) -> None:
        """Attach the single transport loop before worker threads start publishing."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._loop is None or self._loop.is_closed():
                self._loop = loop
                self._drain_pending = False
            self._schedule_drain()

    def subscribe(self, *, after_seq: int | None = None) -> WatchSubscription:
        """Subscribe to live compute events and replay from an optional cursor."""
        self.bind_loop()
        self._drain()
        subscription = self._hub.subscribe(after_seq=after_seq)
        self._subscriptions.add(subscription)
        return subscription

    def unsubscribe(self, subscription: WatchSubscription) -> None:
        """Remove an SSE subscription from the transport loop and wake its consumer."""
        self._subscriptions.discard(subscription)
        subscription.close()

    def snapshot(self) -> dict[str, Any]:
        """Return a coherent, memory-only snapshot for status and SSE resync."""
        with self._lock:
            engines = self.engine_states()
            return {"engines": engines, "active_jobs": [self._view(j.row, j, states=engines)
                                                        for j in self._active.values() if j.row["job_status"] in ACTIVE]}

    def engine_states(self) -> dict[str, dict[str, Any]]:
        """Observe current engine telemetry, queue depths, and cached OS samples."""
        with self._lock:
            states = self._runtime()
            for engine, state in states.items():
                queued = sum(j.row["engine"] == engine and j.row["job_status"] == "queued" for j in self._active.values())
                state["queue_depth"] = state.get("queue_depth", 0) + queued
                job = self._active.get(state.get("active_job_id"))
                state.update(self._health(job, state), phase=job.row["phase"] if job is not None else state.get("phase"))
                state["output_tail"] = job.row["output_tail"][-4000:] if job is not None else ""
                state["active_count"] = state.get("active_count", int(state["state"] in ("starting", "busy", "stopping")))
            return states

    def submit(self, operation: str, engine: str, request: Mapping[str, Any], runtime_s: float | None,
               run: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], Future[dict[str, Any]]]:
        """Persist and enqueue one operation; return its initial record and completion future."""
        job_id = f"cjob_{secrets.token_hex(12)}"
        now = time.time()
        job = _Job(dict(job_id=job_id, operation=operation, engine=engine, job_status="queued", phase="queued",
                        created_at=now, updated_at=now, started_at=None, finished_at=None, receipt_id=None,
                        result=None, error=None, output_tail="", cancel_reason=None))
        with self._submit_lock:
            with self._lock:
                if self._closed.is_set():
                    raise RuntimeError("Compute job manager is closed")
                if sum(j.row["engine"] == engine for j in self._active.values()) >= _MAX_PENDING:
                    raise ValueError(f"The {engine} compute queue is full")
            if not self._lease_held:
                self._leases.callback((self._library.root / "job-leases" / self._owner).unlink, missing_ok=True)
                self._leases.enter_context(self._library.job_lease(self._owner))
                self._lease_held = True
            self._library.insert_job(job.row, request, self._owner)
            with self._lock:
                self._active[job_id] = job
                job.invocation = (runtime_s, run)
                if engine not in self._pools:
                    self._pools[engine] = ThreadPoolExecutor(max_workers=_WORKERS.get(engine, 1),
                                                            thread_name_prefix=f"compute-{engine}")
                if self._sampler is None:
                    self._sampler = threading.Thread(target=self._sample_loop, name="compute-health", daemon=True)
                    self._sampler.start()
                submitted = self._emit(job)
                self._dispatch(engine)
        return submitted, job.done

    def _dispatch(self, engine: str) -> None:
        if self._closed.is_set():
            return
        jobs = [job for job in self._active.values() if job.row["engine"] == engine]
        slots = _WORKERS.get(engine, 1) - sum(job.task is not None for job in jobs)
        for job in jobs:
            if slots <= 0:
                break
            if job.task is None and job.invocation is not None and not job.cancel.is_set():
                job.task = self._pools[engine].submit(self._execute, job, *job.invocation)
                job.invocation = None
                slots -= 1

    async def wait(self, job_id: str, wait_s: float = 25.0, tail_chars: int = 4000,
                   *, completion: Future[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        """Wait at most 45 seconds without allowing disconnects to cancel execution."""
        self.bind_loop()
        seconds = wait_window(wait_s)
        with self._lock:
            job = self._active.get(job_id)
            done = completion or (job.done if job is not None else None)
            if seconds and done is not None:
                loop = asyncio.get_running_loop()
                wrapped = job.waiters.get(loop) if job is not None else None
                if wrapped is None:
                    wrapped = asyncio.wrap_future(done)
                    if job is not None:
                        job.waiters[loop] = wrapped
            else:
                wrapped = None
        if wrapped is not None:
            try:
                row = await asyncio.wait_for(asyncio.shield(wrapped), seconds)
                with self._lock:
                    return self._view(row, job, tail_chars=tail_chars)
            except TimeoutError:
                return await asyncio.to_thread(self.status, job_id, tail_chars)
        return await asyncio.to_thread(self.status, job_id, tail_chars)

    def status(self, job_id: str, tail_chars: int = 4000) -> dict[str, Any] | None:
        """Return instantaneous in-flight metadata or a persisted terminal job."""
        with self._lock:
            if (job := self._active.get(job_id)) is not None:
                return self._view(job.row, job, tail_chars=tail_chars)
        rows = self._library.job_history(job_id=job_id, limit=1)
        with self._lock:
            return self._view(rows[0], tail_chars=tail_chars) if rows else None

    def list(self, status: str = "active", engine: str = "", limit: int = 20) -> list[dict[str, Any]]:
        """List active or recent job summaries filtered by lifecycle status and engine."""
        if status not in ACTIVE | _TERMINAL | {"active", "all"}:
            raise ValueError("Invalid job status filter")
        engine = "lean4" if engine == "lean" else engine
        limit = max(0, min(200, limit))
        if status not in ACTIVE | {"active"}:
            rows = self._library.job_history(status=status, engine=engine, limit=limit, include_result=False)
            with self._lock:
                return [self._view(job.row, job) if (job := self._active.get(row["job_id"])) else self._view(row)
                        for row in rows]
        with self._lock:
            matching = (j for j in self._active.values() if (not engine or engine == j.row["engine"])
                        and (status == "active" or j.row["job_status"] == status))
            return [self._view(j.row, j) for j in sorted(matching, key=lambda j: j.row["updated_at"], reverse=True)[:limit]]

    def cancel(self, job_id: str, reason: str = "") -> dict[str, Any] | None:
        """Cancel a queued job immediately or signal only the targeted running exchange."""
        with self._lock:
            job = self._active.get(job_id)
            if job is not None and not job.cancel.is_set() and job.row["job_status"] in ACTIVE:
                job.cancel.set()
                job.row["cancel_reason"] = reason.strip()[:4000] or None
                queued = job.task is None or job.task.cancel()
                if not queued:
                    self._emit(job)
            else:
                queued = False
        if queued:
            self._finish(job, None, None)
        return self.status(job_id)

    async def cancel_and_wait(self, job_id: str, reason: str = "") -> dict[str, Any] | None:
        """Signal cancellation and briefly allow the engine to reap its process group."""
        job = await asyncio.to_thread(self.cancel, job_id, reason)
        if job is not None and job["running"]:
            return await self.wait(job_id, 2.0)
        return job

    def close(self) -> None:
        """Signal all jobs, join executor and sampler threads, and stop accepting work."""
        with self._submit_lock, self._lock:
            self._closed.set()
            jobs = list(self._active.values())
        for job in jobs:
            self.cancel(job.row["job_id"], "Workspace is shutting down")
        for pool in self._pools.values():
            pool.shutdown(wait=True)
        for job in jobs:
            job.done.result()
        if self._sampler is not None:
            self._sampler.join()
        self._leases.close()
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._close_subscriptions)
            except RuntimeError:
                # The transport loop already closed; no stream is still listening.
                return

    def _close_subscriptions(self) -> None:
        for subscription in tuple(self._subscriptions):
            self.unsubscribe(subscription)

    def _execute(self, job: _Job, runtime_s: float | None, run: Callable[[], dict[str, Any]]) -> None:
        result, error = None, None
        try:
            if not job.cancel.is_set():
                with self._lock:
                    job.started = time.monotonic()
                    now = time.time()
                    job.last_activity = now
                    phase = {"lean_verify": "pass1_compile", "lean_goal": "lsp_goal"}.get(job.row["operation"], "executing")
                    job.row.update(job_status="running", phase=phase, started_at=now, updated_at=now)
                    self._emit(job)
                self._library.update_job(job.row)
                deadline = job.started + runtime_s if runtime_s is not None else None
                context = JobContext(job.row["job_id"], job.cancel, lambda text: self._output(job, text),
                                     lambda phase: self._phase(job, phase), lambda: self._state(job), deadline)
                token = current_job.set(context)
                try:
                    context.budget(None)
                    result = run()
                finally:
                    current_job.reset(token)
        except (ValueError, FileExistsError, TimeoutError) as exc:
            error = str(exc)
            if isinstance(exc, FileExistsError):
                result = {"ok": False, "error": "Artifact already exists", "_http_status": 409}
        except ProcessCanceledError:
            error = "Compute job canceled"
        except Exception as exc:
            _LOG.exception("Compute job failed")
            error = str(exc) or type(exc).__name__
        self._finish(job, result, error)

    def _finish(self, job: _Job, result: dict[str, Any] | None, error: str | None) -> None:
        with self._lock:
            now = time.time()
            status = "completed"
            if job.cancel.is_set():
                status, error = "canceled", "Compute job canceled"
            elif error is not None or result is None or not result.get("ok", result.get("verified", True)):
                status = "failed"
                if result is not None:
                    error = error or result.get("error") or next((r["error"] for r in result.get("runs", [])
                                                                  if r.get("error")), None)
            job.row.update(job_status=status, finished_at=now, updated_at=now, result=result,
                           receipt_id=(result or {}).get("receipt_id"), error=error)
            health = self._health(job, {})
            if job.process_health:
                health = {**job.process_health, **{key: health[key] for key in
                          ("last_output_at", "quiet_ms", "output_bytes")}}
            health.update(alive=False, process_state="exited", stall_signal="none", stall_reason="")
            job.row["health"] = health
            persisted = dict(job.row)
        try:
            self._library.update_job(persisted)
        except Exception:
            _LOG.exception("Could not persist compute job result")
            with self._lock:
                job.row.update(job_status="failed", error="Could not persist compute job result")
        with self._lock:
            self._active.pop(job.row["job_id"], None)
            self._emit(job)
            self._dispatch(job.row["engine"])
        job.done.set_result(dict(job.row))

    def _output(self, job: _Job, text: str) -> None:
        with self._lock:
            job.last_activity = job.last_output_at = time.time()
            job.output_bytes += len(text.encode("utf-8", "replace"))
            job.row["output_tail"] = (job.row["output_tail"] + text)[-_MAX_TAIL:]
            if time.monotonic() - job.last_event >= 0.25:
                self._emit(job)

    def _phase(self, job: _Job, phase: str) -> None:
        with self._lock:
            job.last_activity = time.time()
            job.row.update(phase=phase, updated_at=job.last_activity)
            self._emit(job)
        self._library.update_job(dict(job.row))

    def _state(self, job: _Job) -> None:
        with self._lock:
            job.last_activity = time.time()
            self._emit(job)

    def _health(self, job: _Job | None, state: Mapping[str, Any], elapsed: int | None = None) -> dict[str, Any]:
        pid = state.get("pid")
        sample = self._samples.get(pid, {}) if pid is not None else {}
        alive = bool(state.get("alive", pid is not None)) and sample.get("process_state") != "exited"
        cpu = sample.get("cpu_pct")
        quiet = max(0, int((time.time() - job.last_activity) * 1000)) if job is not None else 0
        signal, reason = "none", ""
        if pid is not None and not alive:
            signal, reason = "process_dead", "The observed process has exited."
        elif alive and quiet >= 60_000 and cpu is not None:
            if cpu >= 80:
                signal, reason = "high_cpu_no_output", "High CPU with no output or progress for at least one minute."
            elif cpu < 1:
                signal, reason = "idle_no_output", "Little CPU or output for at least one minute."
        return dict(alive=alive, pid=pid, process_state=sample.get("process_state", "unknown" if alive else "exited" if pid else "none"),
                    cpu_pct=cpu, cpu_user_s=sample.get("cpu_user_s"), cpu_sys_s=sample.get("cpu_sys_s"),
                    rss_mb=sample.get("rss_mb"), elapsed_ms=state.get("elapsed_ms", 0) if elapsed is None else elapsed,
                    last_output_at=job.last_output_at if job is not None else None,
                    quiet_ms=quiet, output_bytes=job.output_bytes if job is not None else 0,
                    stall_signal=signal, stall_reason=reason)

    def _view(self, row: Mapping[str, Any], job: _Job | None = None, *, tail_chars: int = 4000,
              states: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        running = row["job_status"] in ACTIVE
        engines = self.engine_states() if states is None else states
        engine = engines.get(row["engine"], {})
        # Multi-engine artifacts/cross-checks may be active on a different resident worker.
        for state in engines.values():
            if state.get("active_job_id") == row["job_id"]:
                engine = state
                break
            if child := next((p for p in state.get("processes", ()) if p["active_job_id"] == row["job_id"]), None):
                engine = {**state, "pid": child["pid"], "alive": child["pid"] is not None,
                          "active_job_id": child["active_job_id"], "phase": row["phase"]}
                break
        started, finished = row["started_at"], row["finished_at"]
        elapsed = max(0, int(((finished or time.time()) - started) * 1000)) if started is not None else 0
        size = max(0, min(_MAX_TAIL, tail_chars))
        tail = row["output_tail"][-size:] if size else ""
        health = (self._health(job, engine if engine.get("active_job_id") == row["job_id"] else {}, elapsed)
                  if running else {**row.get("health", self._health(job, {}, elapsed)), "elapsed_ms": elapsed})
        hint = _HINT if running else ""
        if running and health["stall_reason"]:
            hint += " Review the output and advisory health before deciding whether to cancel with a reason."
        return {**row, "running": running, "status": row["job_status"], "elapsed_ms": elapsed,
                "cancellable": running and (job is None or not job.cancel.is_set()), "output_tail": tail,
                "engine_state": engine, "health": health, "next_action": hint}

    def _emit(self, job: _Job) -> dict[str, Any]:
        job.last_event = time.monotonic()
        states = self.engine_states()
        record = self._view(job.row, job, states=states)
        if record["running"] and record["health"]["pid"] is not None:
            job.process_health = record["health"]
        # Include the complete terminal record only once for each transition.
        self._frames.append(("compute_job", {**record, "job": record, "ok": True}))
        for engine, runtime in states.items():
            if engine == job.row["engine"] or runtime.get("active_job_id") == job.row["job_id"]:
                self._emit_engine(engine, runtime)
        self._schedule_drain()
        return record

    def _emit_engine(self, engine: str, runtime: dict[str, Any]) -> None:
        self._engine_keys[engine] = tuple(runtime.get(key) for key in ("state", "pid", "active_job_id", "phase", "queue_depth"))
        self._frames.append(("compute_engine", {"engine": engine, "runtime": runtime}))

    def _schedule_drain(self) -> None:
        if self._frames and not self._drain_pending and self._loop is not None and not self._loop.is_closed():
            self._drain_pending = True
            try:
                self._loop.call_soon_threadsafe(self._drain)
            except RuntimeError:
                # The transport may close while a worker is publishing its last event.
                self._drain_pending = False

    def _drain(self) -> None:
        with self._lock:
            frames = tuple(self._frames)
            self._frames.clear()
            self._drain_pending = False
        for event, data in frames:
            self._hub.publish(event, data)

    def _sample_loop(self) -> None:
        previous: dict[int, dict[str, Any]] = {}
        last = time.monotonic()
        while not self._closed.wait(1.0):
            states = self._runtime()
            pids = {pid for state in states.values() for pid in state.get("pids", [state.get("pid")]) if pid is not None}
            samples = _sample_processes(pids)
            now = time.monotonic()
            for pid, sample in samples.items():
                before = previous.get(pid)
                keys = ("cpu_user_s", "cpu_sys_s")
                if before is not None and all(sample[key] is not None and before[key] is not None for key in keys):
                    delta = sum(sample[key] - before[key] for key in keys)
                    if delta >= 0:
                        sample["cpu_pct"] = round(100 * delta / (now - last), 2)
            previous, last = samples, now
            with self._lock:
                self._samples = samples
                for job in self._active.values():
                    if job.row["job_status"] == "running":
                        self._emit(job)
                for engine, state in self.engine_states().items():
                    key = tuple(state.get(key) for key in ("state", "pid", "active_job_id", "phase", "queue_depth"))
                    if self._engine_keys.get(engine) != key:
                        self._emit_engine(engine, state)
                self._schedule_drain()


def _cpu_seconds(value: str) -> float:
    total = 0.0
    for part in value.split(":"):
        total = total * 60 + float(part)
    return total


def _sample_processes(pids: set[int]) -> dict[int, dict[str, Any]]:
    if not pids:
        return {}
    darwin = sys.platform == "darwin"
    columns = "pid=,state=,%cpu=,rss=" + (",utime=,stime=" if darwin else ",time=")
    try:
        result = run_argv(["/bin/ps", "-p", ",".join(map(str, sorted(pids))), "-o", columns], timeout=1.0)
    except OSError:
        return {}
    samples = {}
    for line in result.stdout.decode(errors="replace").splitlines():
        try:
            pid, state, cpu, rss, *times = line.split()
            process_state = {"R": "running", "S": "sleeping", "I": "sleeping", "U": "waiting",
                             "D": "waiting", "T": "stopped", "Z": "exited"}.get(state[0], "unknown")
            samples[int(pid)] = dict(pid=int(pid), process_state=process_state, cpu_pct=float(cpu),
                                     rss_mb=round(int(rss) / 1024, 3),
                                     cpu_user_s=_cpu_seconds(times[0]) if darwin else None,
                                     cpu_sys_s=_cpu_seconds(times[1]) if darwin else None)
        except (IndexError, ValueError):
            continue
    return samples
