"""Background maintenance loops owned by the workspace server process.

Jobs run blocking work in the shared WorkPool with a bounded timeout. Failures are logged
with their cause and recorded in ``status()``; a failing job never stops the others.
Bundles contribute jobs through an optional ``background_jobs(config)`` method returning
``BackgroundJob`` values: documents maintenance and iCloud self-check, the transcript index
warm-up, and the Colab CCU sampler / GCP credit reconciler of the control panel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import re
import sys
import time
from typing import Any

from mpcore.cache import ArtifactCache, WorkPool
from mpcore.process import ProcessResult, run_argv
from mpworkspace.web_links import WEB_LINK_KEEP_BYTES, WEB_LINK_SUBDIR, sweep_flat_cache

CACHE_SWEEP_DELAY_SECONDS = 60.0
CACHE_SWEEP_INTERVAL_SECONDS = 6 * 3600.0
# Derivative cache caps (namespace -> bytes); entries beyond the cap are evicted oldest first.
# Build trees (texbuild), the translation database and the iCloud self-check are maintained by
# the documents bundle through its background_jobs(config) hook.
ARTIFACT_CACHE_CAPS: tuple[tuple[str, int], ...] = (
    ("conversions", 512 * 1024 * 1024),
    ("tex-pdf", 512 * 1024 * 1024),
    ("figures", 512 * 1024 * 1024),
    ("furniture", 8 * 1024 * 1024),
)
_BELL_HOOKS = ("alert-bell[1]", "alert-bell[80]")
_BELL_URL_RE = re.compile(r"^http://127[.]0[.]0[.]1:[0-9]+(/[A-Za-z0-9._/-]*)?$")


@dataclass(frozen=True)
class BackgroundJob:
    """A named blocking maintenance callable; ``interval_s=None`` runs it once.

    ``retry_s`` (optional) replaces the interval after a failed run, so a job waiting for a
    dependency (for example the tmux server) recovers quickly without polling when healthy.
    """

    name: str
    run: Callable[[], Any]
    interval_s: float | None = None
    initial_delay_s: float = 0.0
    timeout_s: float = 300.0
    retry_s: float | None = None


@dataclass
class _JobState:
    runs: int = 0
    failures: int = 0
    last_ok_at: float | None = None
    last_error: str | None = None
    last_result: Any = None
    extra: dict[str, Any] = field(default_factory=dict)


def _log(message: str) -> None:
    sys.stderr.write(f"[workspace] {message}\n")
    sys.stderr.flush()


class BackgroundLoops:
    """Schedule background jobs on the running event loop and record their outcomes."""

    def __init__(self, pool: WorkPool, *, log: Callable[[str], None] = _log) -> None:
        self._pool = pool
        self._log = log
        self._jobs: list[BackgroundJob] = []
        self._states: dict[str, _JobState] = {}
        self._tasks: list[asyncio.Task[None]] = []

    def add(self, job: BackgroundJob) -> None:
        """Register a job before start(); names must be unique."""
        if job.name in self._states:
            raise ValueError(f"Duplicate background job {job.name!r}.")
        if job.interval_s is not None and job.interval_s <= 0:
            raise ValueError("interval_s must be positive or None.")
        self._jobs.append(job)
        self._states[job.name] = _JobState()

    def extend(self, jobs: Iterable[BackgroundJob]) -> None:
        for job in jobs:
            self.add(job)

    async def run_once(self, job: BackgroundJob) -> bool:
        """Run one job iteration in the pool; record success or the failure cause."""
        state = self._states[job.name]
        state.runs += 1
        try:
            state.last_result = await self._pool.submit(job.run, timeout=job.timeout_s)
        except Exception as exc:  # each job's failure is logged and recorded, never propagated
            state.failures += 1
            state.last_error = f"{type(exc).__name__}: {exc}"
            self._log(f"background job {job.name} failed: {state.last_error}")
            return False
        state.last_ok_at = time.time()
        state.last_error = None
        return True

    async def _loop(self, job: BackgroundJob) -> None:
        if job.initial_delay_s > 0:
            await asyncio.sleep(job.initial_delay_s)
        while True:
            ok = await self.run_once(job)
            if ok and job.interval_s is None:
                return
            delay = job.retry_s if (not ok and job.retry_s is not None) else job.interval_s
            if delay is None:
                return
            await asyncio.sleep(delay)

    def start(self) -> None:
        """Start every registered job on the current event loop."""
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._loop(job), name=f"workspace-bg-{job.name}") for job in self._jobs]

    async def stop(self) -> None:
        """Cancel running loops and wait for them to unwind."""
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def status(self) -> dict[str, dict[str, Any]]:
        """Return a snapshot of runs, failures, last success time and last error per job."""
        return {
            name: {"runs": s.runs, "failures": s.failures, "last_ok_at": s.last_ok_at, "last_error": s.last_error}
            for name, s in self._states.items()
        }


def sweep_derivative_caches(
    cache_dir: Path,
    *,
    artifact_caps: Sequence[tuple[str, int]] = ARTIFACT_CACHE_CAPS,
) -> dict[str, int]:
    """Cap the content-addressed derivative caches and the fetched web-link cache; return evicted counts."""
    evicted: dict[str, int] = {}
    for namespace, cap in artifact_caps:
        if (cache_dir / namespace).is_dir():
            evicted[namespace] = ArtifactCache(cache_dir, namespace, max_bytes=cap).sweep()
    if (cache_dir / WEB_LINK_SUBDIR).is_dir():
        evicted[WEB_LINK_SUBDIR] = sweep_flat_cache(cache_dir / WEB_LINK_SUBDIR, WEB_LINK_KEEP_BYTES)
    return evicted


def assert_tmux_bell_url(
    socket_name: str,
    url: str,
    *,
    tmux_bin: str = "tmux",
    runner: Callable[[Sequence[str]], ProcessResult] | None = None,
    check_hooks: bool = False,
) -> bool:
    """Update ``@mp_bell_url`` if needed and optionally warn about missing global bell hooks."""
    if not _BELL_URL_RE.fullmatch(url):
        raise ValueError("Bell URL must be http://127.0.0.1:<port>[/path].")
    run = runner if runner is not None else (lambda argv: run_argv(argv, timeout=5.0))
    current = run([tmux_bin, "-L", socket_name, "show-options", "-gqv", "@mp_bell_url"])
    if current.timed_out:
        raise TimeoutError("tmux show-options timed out")
    if current.returncode != 0:
        raise RuntimeError("tmux server is not running on socket " + socket_name)
    changed = current.stdout.decode("utf-8", "replace").strip() != url
    if changed:
        applied = run([tmux_bin, "-L", socket_name, "set-option", "-g", "@mp_bell_url", url])
        if applied.timed_out or applied.returncode != 0:
            raise RuntimeError("tmux set-option @mp_bell_url failed: "
                               + applied.stderr.decode("utf-8", "replace").strip())
    if check_hooks:
        ok, missing = verify_tmux_bell_hooks(socket_name, tmux_bin=tmux_bin, runner=run)
        if not ok:
            _log(f"WARNING: missing tmux bell hooks on {socket_name}: {', '.join(missing)}")
    return changed


def verify_tmux_bell_hooks(
    socket_name: str, *, tmux_bin: str = "tmux", runner: Callable[[Sequence[str]], ProcessResult] | None = None,
) -> tuple[bool, list[str]]:
    """Return whether both global ingress/watch hooks have commands, and list any missing hooks."""
    run = runner if runner is not None else (lambda argv: run_argv(argv, timeout=5.0))
    hooks = run([tmux_bin, "-L", socket_name, "show-hooks", "-g"])
    if hooks.timed_out:
        raise TimeoutError("tmux show-hooks timed out")
    if hooks.returncode != 0:
        raise RuntimeError("tmux show-hooks failed on socket " + socket_name)
    present = {
        parts[0] for line in hooks.stdout.decode("utf-8", "replace").splitlines()
        if len(parts := line.split(maxsplit=1)) == 2 and parts[1] not in {"''", '""'}
    }
    missing = [hook for hook in _BELL_HOOKS if hook not in present]
    return not missing, missing


def core_background_jobs(
    *,
    config: Any,
    bundles: Sequence[Any] = (),
    tmux_socket: str | None = None,
    bell_url: str | None = None,
    reading: Any | None = None,
) -> list[BackgroundJob]:
    """Build core jobs (cache and reading sweeps, tmux bell URL) plus bundle ``background_jobs(config)``."""
    cache_dir = Path(config.cache_dir)
    jobs = [BackgroundJob(
        "cache-sweeper", lambda: sweep_derivative_caches(cache_dir),
        interval_s=CACHE_SWEEP_INTERVAL_SECONDS, initial_delay_s=CACHE_SWEEP_DELAY_SECONDS, timeout_s=1800.0,
    )]
    sweep_reading = getattr(reading, "sweep_missing", None)
    if callable(sweep_reading):
        # Legacy read_sweep rode the cache sweeper: same delay, same cadence.
        jobs.append(BackgroundJob("reading-sweep", sweep_reading, interval_s=CACHE_SWEEP_INTERVAL_SECONDS,
                                  initial_delay_s=CACHE_SWEEP_DELAY_SECONDS, timeout_s=600.0))
    if tmux_socket is not None and bell_url is not None:
        jobs.append(BackgroundJob(
            "tmux-bell-url", lambda: assert_tmux_bell_url(tmux_socket, bell_url, check_hooks=True),
            interval_s=60.0, timeout_s=20.0, retry_s=2.0,
        ))
    for bundle in bundles:
        provider = getattr(bundle, "background_jobs", None)
        if callable(provider):
            jobs.extend(provider(config))
        store = getattr(bundle, "store", None)
        warm = getattr(store, "warm_index", None)
        if getattr(bundle, "name", "") == "transcripts" and callable(warm):
            jobs.append(BackgroundJob(
                "transcript-warmup", warm, interval_s=300.0, initial_delay_s=2.0, timeout_s=15.0,
            ))
    return jobs
