"""Shared fakes for machine-phase tests: a scripted argv runner and profile builders."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpcore.process import ProcessResult
from mpcli.machine import MachineSettings
from mpcli.manifest import PlatformProfile


def result(argv: Sequence[str], *, stdout: bytes | str = b"", stderr: bytes | str = b"",
           returncode: int | None = 0, timed_out: bool = False) -> ProcessResult:
    """Build a ProcessResult for a fake command."""
    out = stdout.encode() if isinstance(stdout, str) else stdout
    err = stderr.encode() if isinstance(stderr, str) else stderr
    return ProcessResult(argv=list(argv), returncode=returncode, stdout=out, stderr=err,
                         timed_out=timed_out, duration_ms=0)


Handler = Callable[[list[str], dict[str, Any]], ProcessResult | None]


@dataclass
class Call:
    argv: list[str]
    env: dict[str, str] | None
    cwd: str | None
    capture: bool
    timeout: float | None


@dataclass
class FakeRunner:
    """Record every argv; the first handler whose prefix matches answers, else exit 0.

    `strict=True` fails on any argv without a matching handler, which keeps tests honest
    about the exact command surface.
    """

    handlers: list[tuple[tuple[str, ...], Handler | ProcessResult | int]] = field(default_factory=list)
    strict: bool = False
    calls: list[Call] = field(default_factory=list)

    def on(self, *prefix: str, reply: Handler | ProcessResult | int | str = 0) -> FakeRunner:
        """Register a reply for argv starting with prefix (an int is an exit code, str is stdout)."""
        self.handlers.append((tuple(prefix), reply))  # type: ignore[arg-type]
        return self

    def __call__(self, argv: Sequence[str], *, env=None, cwd=None, timeout=None, capture=True,
                 input_bytes=None) -> ProcessResult:
        items = list(argv)
        self.calls.append(Call(items, dict(env) if env is not None else None,
                               str(cwd) if cwd is not None else None, capture, timeout))
        for prefix, reply in self.handlers:
            if tuple(items[:len(prefix)]) == prefix:
                if isinstance(reply, ProcessResult):
                    return reply
                if isinstance(reply, bool):
                    raise TypeError("Use an int exit code, not bool.")
                if isinstance(reply, int):
                    return result(items, returncode=reply)
                if isinstance(reply, str):
                    return result(items, stdout=reply)
                answered = reply(items, {"env": env, "cwd": cwd, "capture": capture, "input": input_bytes})
                return answered if answered is not None else result(items)
        if self.strict:
            raise AssertionError(f"Unexpected command: {items!r}")
        return result(items)

    def argvs(self) -> list[list[str]]:
        """All recorded argv lists in order."""
        return [call.argv for call in self.calls]

    def ran(self, *prefix: str) -> bool:
        """True when any recorded argv starts with prefix."""
        return any(tuple(call.argv[:len(prefix)]) == prefix for call in self.calls)


def make_profile(tmp_path: Path, *, packages_dir: Path | None = None, shell_dir: Path | None = None,
                 skip_phases: Sequence[str] = (), **fields: Any) -> PlatformProfile:
    """Build a validated profile whose state and cache roots live under tmp_path."""
    machine = MachineSettings(
        packages_dir=str(packages_dir) if packages_dir else None,
        shell_dir=str(shell_dir) if shell_dir else None,
        skip_phases=list(skip_phases),
    )
    return PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"),
                           machine=machine, **fields)
