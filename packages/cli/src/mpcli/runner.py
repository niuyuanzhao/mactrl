"""Argv runner contract for machine phases: captured (bounded) or streamed to the terminal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import subprocess
import time
from typing import Protocol

from mpcore.process import ProcessResult, run_argv

CAPTURE_TIMEOUT_S = 600.0
CAPTURE_LIMIT_BYTES = 16 * 1024 * 1024


class Runner(Protocol):
    """Execute one argv; `env` entries are layered over the current process environment."""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | str | None = None,
        timeout: float | None = None,
        capture: bool = True,
        input_bytes: bytes | None = None,
    ) -> ProcessResult: ...


def _merged_env(env: Mapping[str, str] | None) -> dict[str, str] | None:
    if env is None:
        return None
    merged = dict(os.environ)
    merged.update(env)
    return merged


def system_runner(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    timeout: float | None = None,
    capture: bool = True,
    input_bytes: bytes | None = None,
) -> ProcessResult:
    """Run argv without a shell; captured runs are bounded, streamed runs inherit the terminal."""
    if capture or input_bytes is not None:
        return run_argv(
            argv, timeout=timeout or CAPTURE_TIMEOUT_S, max_output_bytes=CAPTURE_LIMIT_BYTES,
            cwd=cwd, env=_merged_env(env), input_bytes=input_bytes,
        )
    # Streamed runs (brew upgrade, installers) keep the controlling terminal so progress
    # and interactive prompts reach the operator; there is no output to bound.
    start = time.monotonic()
    try:
        completed = subprocess.run(
            list(argv), cwd=os.fspath(cwd) if cwd is not None else None,
            env=_merged_env(env), timeout=timeout, check=False,
        )
        returncode: int | None = completed.returncode
        timed_out = False
    except subprocess.TimeoutExpired:
        returncode, timed_out = None, True
    return ProcessResult(
        argv=list(argv), returncode=returncode, stdout=b"", stderr=b"", timed_out=timed_out,
        duration_ms=round((time.monotonic() - start) * 1000.0, 3),
    )


def succeeded(result: ProcessResult) -> bool:
    """Return True only for a completed, zero-exit run."""
    return not result.timed_out and result.returncode == 0


def checked_run(
    runner: Runner, argv: Sequence[str], *, env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None, capture: bool = False, timeout: float | None = None,
    error_cls: type[Exception] = RuntimeError,
) -> ProcessResult:
    """Run argv via ``runner``, raising ``error_cls(describe_failure(result))`` on timeout or nonzero exit."""
    kwargs: dict[str, object] = {"capture": capture, "timeout": timeout if timeout is not None else (600.0 if capture else None)}
    if env is not None:
        kwargs["env"] = env
    if cwd is not None:
        kwargs["cwd"] = cwd
    result = runner(list(argv), **kwargs)  # type: ignore[arg-type]
    if not succeeded(result):
        raise error_cls(describe_failure(result))
    return result


def describe_failure(result: ProcessResult) -> str:
    """Render a short, secret-free failure cause for an argv run."""
    command = " ".join(result.argv[:3])
    if result.timed_out:
        return f"`{command}` timed out"
    detail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
    tail = f": {detail[-1][:200]}" if detail else ""
    return f"`{command}` exited {result.returncode}{tail}"
