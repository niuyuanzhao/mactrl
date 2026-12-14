"""Keep a menu pane attached to its official background session across worker respawns.

The attach client is a child process with the pane's terminal; an official respawn
makes it exit exactly like a person detaching, so the controller's attach verdict
decides whether to reattach. A pane lives for days: when the installed supervisor
changed, the loop re-executes itself into ``attach`` (same pid, same terminal) after
the new code has proven it starts.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mpcore.process import run_argv

from .session_supervisor_claude import ClaudeCLI
from .session_supervisor_state import SessionError, version_tuple
from .session_supervisor_status import close_message
from .supervisor import lease

LOADED_AT = time.time()
_PACKAGE = Path(__file__).resolve().parent
_CODE_GLOBS = ("session_supervisor*.py", "handoff_recovery.py", "supervisor.py")
_KEPT_MESSAGE_S = 6
_RAPID_EXIT_S = 5
_RAPID_EXIT_LIMIT = 3
_CLIENT_STOP_S = 10
_SELF_CHECK_S = 30


def _newest_code_mtime() -> float:
    newest = 0.0
    for pattern in _CODE_GLOBS:
        for path in _PACKAGE.glob(pattern):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
    return newest


def code_identity(entry: Sequence[str]) -> tuple[str, float]:
    """Where this program would start from now and how new its code is."""
    return os.path.realpath(entry[0]), _newest_code_mtime()


def entry_starts(entry: Sequence[str]) -> bool:
    """The command ``entry`` answers ``--help`` with exit 0 in time: safe to re-execute into.

    A half-written edit or a broken install fails this check, so a long-lived process
    keeps the code that runs instead of replacing itself with code that cannot start.
    """
    try:
        check = run_argv([*entry, "--help"], timeout=_SELF_CHECK_S)
    except (OSError, ValueError):
        return False
    return not check.timed_out and check.returncode == 0


def source_changed(entry: Sequence[str], loaded: tuple[str, float]) -> bool:
    """The installed entry or this package's code is newer than the running process, and it starts.

    A half-written edit or a broken install keeps the code that runs: the new entry
    must answer ``--help`` before the pane re-executes into it.
    """
    path, mtime = code_identity(entry)
    if path == loaded[0] and mtime <= LOADED_AT:
        return False
    return entry_starts(entry)


def client_left_session(controller: Any, pid: int) -> bool:
    """The attach client switched to the official agent view (it retitles itself ``claude agents``)."""
    title = controller.host.command_of(pid)
    return len(title) >= 2 and Path(title[0]).name == "claude" and title[1] == "agents"


def _stop_client(proc: subprocess.Popen[bytes]) -> int:
    proc.terminate()
    try:
        return proc.wait(timeout=_CLIENT_STOP_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()


def attach_loop(controller: Any, cli: ClaudeCLI, short: str, sid: str,
                reexec: Sequence[str] | None = None) -> int:
    """Attach the pane to ``short`` until the person leaves or the session ends; return the exit status.

    ``reexec`` is the argv prefix (entry plus global flags) to re-execute into when the
    installed code changed.
    """
    rapid_exits = 0
    held = lease(cli.binary)
    loaded = code_identity(reexec) if reexec else ("", 0.0)
    while True:
        if reexec and source_changed(reexec, loaded):
            argv = [*reexec, "attach", "--job", short, "--session-id", sid]
            os.execv(argv[0], argv)
        row = controller.find(short=short)
        worker_pid = row.get("pid") if row else None
        client = controller.attach_client(cli.binary)
        if client != cli.binary:
            # The loop's own queries follow its client: the copy the pane started from is
            # pruned by the rollout that moved everything past it.
            following = lease(client)
            if held is not None:
                held.close()
            held = following
            cli = cli.at(client)
            controller.cli = cli
        client_version = controller.version_of(client)
        daemon = cli.daemon()
        started = time.monotonic()
        # A child, never execve: an official worker replacement must stay
        # distinguishable from a dead pane. It owns the pane's terminal.
        attach_env = dict(cli.env)
        if "TMUX" in attach_env:
            attach_env.setdefault("COLORTERM", "truecolor")
            attach_env.setdefault("CLAUDE_CODE_TMUX_TRUECOLOR", "1")
        proc = subprocess.Popen([client, "attach", short], env=attach_env, cwd=cli.cwd)
        swapped = left = False
        while True:
            try:
                returncode = proc.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                pass
            # A rollout is about to switch the daemon: an old client left connected would
            # bring an old daemon back. Step aside for a newer client.
            marker = controller.rollout_target()
            try:
                older = bool(marker) and (client_version is None or
                                          version_tuple(client_version) < version_tuple(marker["target_version"]))
            except SessionError:
                older = False
            # /exit, Ctrl+C and Ctrl+D switch the client to the agent view instead of
            # leaving; the person meant to close the session.
            left = client_left_session(controller, proc.pid)
            if older or left:
                returncode = _stop_client(proc)
                swapped = not left
                break
        if swapped:
            continue
        if left:
            outcome, detail = controller.close(short, sid)
            print("\r\n" + close_message(outcome, detail, short) + "\r\n", file=sys.stderr, flush=True)
            if outcome == "kept":
                time.sleep(_KEPT_MESSAGE_S)       # the window closes right after; let it be read
            if held is not None:
                held.close()
            return 0
        verdict = controller.after_attach_exit(short, sid, worker_pid, daemon.get("pid") if daemon else None)
        if verdict == "reattach":
            # Only a tight loop is a fault; a pane legitimately outlives many upgrades.
            rapid_exits = rapid_exits + 1 if time.monotonic() - started < _RAPID_EXIT_S else 0
            if rapid_exits > _RAPID_EXIT_LIMIT:
                raise SessionError("attach_replacement_loop")
            continue
        if held is not None:
            held.close()
        if verdict in ("detached", "ended", "gone"):
            return returncode
        raise SessionError("attach_exit_unverified")
