"""Legacy `update <name>` verbs forwarded by macctl for mphost: tmux."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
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


def _host(profile: Any) -> tuple[HostSettings, Path | None]:
    settings = getattr(profile, "host", None)
    loaded = settings_for_profile(profile)
    base = loaded[1] if loaded else None
    if isinstance(settings, HostSettings):
        return settings, base
    if loaded is None:
        raise HostCommandError("no host settings: declare machine.host_dir with a host.yaml")
    return loaded[0], base


def _tmux(profile: Any, argv: list[str], runner: RunnerFn, probe: ProbeFn | None, out: Callable[[str], None]) -> int:
    if argv:
        out("usage: macctl tmux")
        return 2
    host, _ = _host(profile)
    result = run_tmux_phase(profile, dry_run=False, runner=runner, settings=host)
    for line in [*result.notes, *result.failures]:
        out(line)
    return 0 if result.ok else 1


_HANDLERS = {"tmux": _tmux}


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
    handler = _HANDLERS.get(name)
    if handler is None:
        emit(f"mphost does not handle {name!r}; known: {', '.join(sorted(_HANDLERS))}")
        return 2
    try:
        return handler(profile, list(argv), runner or run_argv, probe, emit)
    except (HostCommandError, ModuleNotFoundError, FileNotFoundError, ValueError) as exc:
        print(f"macctl {name}: {exc}", file=sys.stderr, flush=True)
        return 1
