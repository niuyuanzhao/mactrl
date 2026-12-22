"""Legacy `update <name>` verbs forwarded by macctl for mphost: tmux."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import sys
import time
from typing import Any

from mpcore.process import ProcessResult, run_argv

from mphost.phase import run_tmux_phase
from mphost.settings import HostSettings, settings_for_profile

RunnerFn = Callable[[Sequence[str]], ProcessResult]
ProbeFn = Callable[[int], bool]


class HostCommandError(Exception):
    """A declaration the command needs is missing; the message says which."""


def macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    runner: RunnerFn | None = None,
    probe: ProbeFn | None = None,
    out: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run one forwarded legacy host verb; returns the process exit code (2 for usage errors)."""
    emit = out or (lambda line: print(line, flush=True))
    if name != "tmux":
        emit(f"mphost does not handle {name!r}; known: tmux")
        return 2
    if argv:
        emit("usage: macctl tmux")
        return 2
    try:
        host = getattr(profile, "host", None)
        loaded = settings_for_profile(profile)
        if not isinstance(host, HostSettings):
            if loaded is None:
                raise HostCommandError("no host settings: declare machine.host_dir with a host.yaml")
            host = loaded[0]
        result = run_tmux_phase(profile, dry_run=False, runner=runner or run_argv, settings=host)
        for line in [*result.notes, *result.failures]:
            emit(line)
        return 0 if result.ok else 1
    except (HostCommandError, ModuleNotFoundError, FileNotFoundError, ValueError) as exc:
        print(f"macctl {name}: {exc}", file=sys.stderr, flush=True)
        return 1
