"""Shared fakes for mphost tests: an in-memory launchctl and process results."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
import plistlib

from mpcore.process import ProcessResult


def result(argv: Sequence[str], *, stdout: bytes = b"", stderr: bytes = b"", rc: int | None = 0) -> ProcessResult:
    return ProcessResult(argv=list(argv), returncode=rc, stdout=stdout, stderr=stderr, timed_out=False, duration_ms=0.0)


class FakeLaunchctl:
    """launchctl stand-in. `jobs` maps targets to a running PID (None = loaded but idle).

    Hooks let a test model what the job does on load, SIGHUP or kickstart.
    """

    def __init__(self, domain: str = "gui/501") -> None:
        self.domain = domain
        self.jobs: dict[str, int | None] = {}
        self.calls: list[list[str]] = []
        self.next_pid = 4242
        self.fail_start = False
        self.on_bootstrap: Callable[[str, dict], None] = lambda target, plist: None
        self.on_start: Callable[[str], None] = lambda target: None
        self.on_bootout: Callable[[str], None] = lambda target: None

    def __call__(self, argv: Sequence[str]) -> ProcessResult:
        cmd = list(argv)
        self.calls.append(cmd)
        sub = cmd[1]
        if sub == "print":
            if cmd[2] not in self.jobs:
                return result(cmd, stderr=b"Could not find service", rc=3)
            pid = self.jobs[cmd[2]]
            text = f"state = running\npid = {pid}\n" if pid else "state = waiting\n"
            return result(cmd, stdout=text.encode())
        if sub == "bootstrap":
            plist = plistlib.loads(Path(cmd[3]).read_bytes())
            target = f"{cmd[2]}/{plist['Label']}"
            self.jobs[target] = None if self.fail_start else self.next_pid
            self.on_bootstrap(target, plist)
            return result(cmd)
        if sub == "bootout":
            self.jobs.pop(cmd[2], None)
            self.on_bootout(cmd[2])
            return result(cmd)
        if sub == "kill" and cmd[2] == "SIGHUP":
            self.on_start(cmd[3])
            return result(cmd)
        if sub == "kickstart":
            target = cmd[-1]
            if not self.fail_start:
                self.jobs[target] = self.next_pid
            self.on_start(target)
            return result(cmd)
        raise AssertionError(f"unexpected launchctl call {cmd}")
