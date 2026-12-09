"""Argv-only adapter over the official Claude Code background-session CLI.

Only the CLI's own JSON and status text identify sessions, the daemon and versions.
A failing command keeps the last line of the CLI's stderr as the error detail so a
person sees why a window closed.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mpcore.process import ProcessResult, run_argv

from .session_supervisor_state import SessionError, version_tuple
from .supervisor import PinnedRelease, ReleaseError, ReleaseLease, pin_release

RunnerFn = Callable[..., ProcessResult]
_UNTRUSTED_RE = re.compile(r"\bnot trusted\b", re.I)
_OUTPUT_LIMIT = 8 * 1024 * 1024
_DETAIL_LIMIT = 400


class ClaudeCLI:
    """One Claude binary path with the environment and directory its commands run in."""

    def __init__(self, binary: Path | str, *, env: Mapping[str, str] | None = None,
                 cwd: Path | str | None = None, runner: RunnerFn = run_argv) -> None:
        self.binary = str(Path(binary).resolve())
        self.env = dict(os.environ if env is None else env)
        self.cwd = None if cwd is None else str(cwd)
        self._runner = runner
        self._version: str | None = None

    def run(self, arguments: Sequence[str], *, timeout: float = 25) -> str:
        """Run one official command; raise ``cli_failed:<command>`` with the CLI's last stderr line."""
        result = self._runner([self.binary, *arguments], timeout=timeout, env=self.env, cwd=self.cwd,
                              max_output_bytes=_OUTPUT_LIMIT)
        if result.timed_out:
            raise SessionError("cli_observation_timeout")
        if result.returncode:
            said = [line.strip() for line in result.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
            raise SessionError("cli_failed:" + (arguments[0] if arguments else "launch"),
                               said[-1][:_DETAIL_LIMIT] if said else None)
        return result.stdout.decode("utf-8", "replace")

    def version(self) -> str:
        """The binary's ``X.Y.Z`` version, asked once per object (a pinned copy never changes)."""
        if self._version is None:
            text = self.run(["--version"], timeout=15).strip().split()
            if not text:
                raise SessionError("version_missing")
            version_tuple(text[0])
            self._version = text[0]
        return self._version

    def sessions(self) -> list[dict[str, Any]]:
        """Every roster row of ``agents --json --all`` (background, interactive and finished)."""
        try:
            rows = json.loads(self.run(["agents", "--json", "--all"]))
        except ValueError:
            raise SessionError("agents_output_invalid") from None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SessionError("agents_output_invalid")
        return rows

    def daemon(self) -> dict[str, str] | None:
        """``{'version', 'pid'}`` of the official supervisor daemon, or None when none runs."""
        try:
            text = self.run(["daemon", "status"], timeout=15)
        except SessionError as exc:
            if str(exc) == "cli_failed:daemon":
                return None
            raise
        fields = {}
        for line in text.splitlines():
            key, sep, value = line.partition(":")
            if sep and key.strip() in ("version", "pid"):
                fields[key.strip()] = value.strip()
        if "version" not in fields:
            raise SessionError("daemon_status_unrecognized")
        version_tuple(fields["version"])
        return fields

    def at(self, binary: Path | str) -> ClaudeCLI:
        """The same environment and directory for another binary."""
        return ClaudeCLI(binary, env=self.env, cwd=self.cwd, runner=self._runner)


def workspace_untrusted(exc: SessionError) -> bool:
    """``--bg`` refused because the folder's trust prompt was never accepted.

    Recognized only by the official refusal text; any other wording is reported as it
    is and never acted on.
    """
    return str(exc) == "cli_failed:--bg" and bool(_UNTRUSTED_RE.search(getattr(exc, "detail", None) or ""))


def binary_version(path: str, env: Mapping[str, str], cwd: str | None) -> str:
    """Version of the executable a worker actually runs; only binaries named ``claude`` are asked."""
    if Path(path).name != "claude":
        raise SessionError("worker_executable_not_claude")
    return ClaudeCLI(path, env=env, cwd=cwd).version()


def pin_cli(cli: ClaudeCLI, root: Path) -> tuple[ClaudeCLI, PinnedRelease]:
    """A CLI on an immutable private copy of ``cli``'s binary under ``root/versions``.

    Workers spawned by a supervisor the CLI starts run from the pinned copy, which a
    package-manager cleanup of the installed path cannot remove.
    """
    probes: dict[str, ClaudeCLI] = {}

    def version_of(path: Path) -> str:
        if str(path) == cli.binary:
            return cli.version()
        return probes.setdefault(str(path), cli.at(path)).version()

    try:
        release = pin_release(cli.binary, root, version_of=version_of)
    except ReleaseError as exc:
        raise SessionError(str(exc)) from None
    return probes.get(str(release.binary)) or cli.at(release.binary), release


def pin_binary(source: Path | str, root: Path | str, *, env: Mapping[str, str] | None = None,
               cwd: Path | str | None = None) -> PinnedRelease:
    """Pin an installed Claude binary for a long-running consumer (pair it with ``supervisor.lease``)."""
    return pin_cli(ClaudeCLI(source, env=env, cwd=cwd), Path(root))[1]


def claude_release_lease(source: Path | str, root: Path | str, *, env: Mapping[str, str] | None = None,
                         cwd: Path | str | None = None) -> ReleaseLease:
    """A ReleaseLease whose version probe runs the Claude binary itself (for the explainer runtime)."""
    base = ClaudeCLI(source, env=env, cwd=cwd)
    return ReleaseLease(source, root, version_of=lambda path: base.at(path).version())
