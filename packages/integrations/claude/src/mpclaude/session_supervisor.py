"""``claude-session-supervisor``: menu windows on official Claude Code background sessions.

Subcommands (global flags go before the subcommand):
  enter --cwd D --mode new|resume [--session-id ID]   start or find the session and attach this pane
  attach --job ID --session-id SID                    reattach a pane to a known background session
  check                                               read-only upgrade check (exit 3: version unattested)
  status                                              what runs for this config, for a person (claude-status)
  unattested                                          inventory writers without attestation, one JSON per line
  bump JOB [--force]                                  official respawn of one session onto this binary
  rollout [--wait S] [--no-force]                     hand off every session (exit 1 failed, 4 deferred)
  reanchor [--wait S]                                 move workers into the anchored tmux tree
  drain [--until S] [--start]                         move sessions left behind as each goes idle
  respawn [--check | --session JOB | --reanchor]      the update-time handoff flow
  attest [--new-binary B] [--keep-fixture] [--record] isolated inventory-shape probe of --binary

Every refusal prints ``{"event": "session_handoff_blocked", "reason": ...}`` and exits 1.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from mpcore.process import run_argv

from .paths import state_dir as mpclaude_state_dir
from .session_supervisor_attach import attach_loop
from .session_supervisor_claude import ClaudeCLI, pin_cli, workspace_untrusted
from .session_supervisor_controller import SessionController
from .session_supervisor_host import anchor_labels_from, entry_argv, host_from_env, tmux_socket_from
from .session_supervisor_state import (
    SessionError, emit, job_id, pid_alive, private_write, read_object, session_id, version_tuple,
)
from .session_supervisor_status import render_status
from .session_supervisor_strings import DRAIN_START

ATTEST_HINT = "claude-session-supervisor --binary {binary} attest --record"
_READ_ONLY = ("check", "unattested", "status", "respawn", "attest")
_PANE_RE = re.compile(r"%\d+")
_NOT_ANCHORED = {"reason": "ran_outside_the_tcc_anchor_and_no_anchored_tmux",
                 "effect": "background_sessions_lose_documents_when_this_terminal_ends"}


def default_state_dir() -> Path:
    """``<mpclaude state>/supervisor``: pinned binaries, attestations and per-config transactions."""
    return mpclaude_state_dir() / "supervisor"


def build_parser() -> argparse.ArgumentParser:
    """The argument parser for every subcommand and global flag."""
    env = os.environ
    parser = argparse.ArgumentParser(prog="claude-session-supervisor", description=__doc__.splitlines()[0])
    parser.add_argument("--binary", default=shutil.which("claude"), help="installed Claude binary")
    parser.add_argument("--state-dir", type=Path, default=None,
                        help="supervisor state (default: <mpclaude state>/supervisor)")
    parser.add_argument("--tmux-socket", default=tmux_socket_from(env), help="tmux socket of the session menu")
    parser.add_argument("--anchor-labels", default=",".join(anchor_labels_from(env)),
                        help="comma-separated launchd labels of the TCC anchor jobs (empty: none)")
    commands = parser.add_subparsers(dest="action", required=True)
    enter = commands.add_parser("enter")
    enter.add_argument("--cwd", required=True, type=Path)
    enter.add_argument("--mode", choices=("new", "resume"), required=True)
    enter.add_argument("--session-id")
    commands.add_parser("check")
    commands.add_parser("status")
    commands.add_parser("unattested")
    attach = commands.add_parser("attach")
    attach.add_argument("--job", required=True)
    attach.add_argument("--session-id", required=True)
    bump = commands.add_parser("bump")
    bump.add_argument("job_id")
    bump.add_argument("--force", action="store_true")
    rollout = commands.add_parser("rollout")
    rollout.add_argument("--wait", type=float, default=30.0)
    rollout.add_argument("--no-force", dest="force", action="store_false")
    reanchor = commands.add_parser("reanchor")
    reanchor.add_argument("--wait", type=float, default=30.0)
    drain = commands.add_parser("drain")
    drain.add_argument("--until", type=float, default=90.0)
    drain.add_argument("--start", action="store_true", help="run it detached, where the tmux tree is anchored")
    respawn = commands.add_parser("respawn")
    mode = respawn.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--session", metavar="JOB")
    mode.add_argument("--reanchor", action="store_true")
    respawn.add_argument("--retry-only", action="store_true",
                         help="run respawn only if a previous attempt left a retry flag")
    respawn.add_argument("--retry-state-file", type=Path, default=None,
                         help="path of the retry flag file (default: <state-dir>/claude-client-retry.flag)")
    respawn.add_argument("--wait", type=float, default=None, help="rollout wait (default $CLAUDE_RESPAWN_WAIT or 30)")
    respawn.add_argument("--workspace-url", default=None, help="Workspace base URL for the explainer recycle")
    attest = commands.add_parser("attest")
    attest.add_argument("--new-binary", help="perform the handoff with this binary (cross-version)")
    attest.add_argument("--keep-fixture", action="store_true")
    attest.add_argument("--record", action="store_true",
                        help="after a passing run, record the binary as an attested inventory writer")
    return parser


def global_flags(args: argparse.Namespace) -> list[str]:
    """The global flags that re-create this invocation's namespace in a child or re-exec."""
    return ["--state-dir", str(args.state_dir), "--tmux-socket", args.tmux_socket,
            "--anchor-labels", args.anchor_labels]


def controller_for(args: argparse.Namespace, cli: ClaudeCLI, *, read_only: bool = False) -> SessionController:
    """A controller over ``cli`` with this invocation's state dir and host settings."""
    labels = tuple(label.strip() for label in args.anchor_labels.split(",") if label.strip())
    host = host_from_env(anchor_labels=labels, tmux_socket=args.tmux_socket)
    return SessionController(cli, state_dir=args.state_dir, host=host, read_only=read_only)


def _attestation_missing(cli: ClaudeCLI) -> None:
    emit("inventory_attestation_missing", version=cli.version(), attest=ATTEST_HINT.format(binary=cli.binary))


def _cmd_enter(args: argparse.Namespace, cli: ClaudeCLI, controller: SessionController) -> int:
    try:
        row = controller.enter(args.mode, args.session_id)
    except SessionError as exc:
        if not workspace_untrusted(exc):
            raise
        print(exc.detail, file=sys.stderr, flush=True)
        # This pane is a terminal: the official trust prompt runs right here.
        row = controller.enter_after_trust_prompt(
            args.mode, args.session_id, lambda: subprocess.Popen([cli.binary], env=cli.env, cwd=cli.cwd))
    pane = cli.env.get("TMUX_PANE")
    if pane and _PANE_RE.fullmatch(pane) and cli.env.get("TMUX"):
        # No -L: $TMUX names the server this pane lives in; a fixed socket could set the
        # option on a same-numbered pane of another server.
        result = run_argv(["tmux", "set-option", "-w", "-t", pane, "@sid", row["sessionId"]], env=cli.env, timeout=5)
        if result.timed_out or result.returncode:
            raise SessionError("pane_session_identity_update_failed")
    return attach_loop(controller, cli, job_id(row["id"]), session_id(row["sessionId"]),
                       [*entry_argv(cli.env), *global_flags(args)])


def cmd_check(args: argparse.Namespace, cli: ClaudeCLI, controller: SessionController) -> int:
    """Read-only upgrade check; exit 3 when the installed version has no attestation."""
    rows = controller.inspect(write_pending=False)
    target = cli.version()
    unattested = version_tuple(target) not in controller.known
    if unattested:
        # Workers this version creates can be handed off later only once attested.
        _attestation_missing(cli)
    pending = [r for r in rows if r["decision"] in ("eligible_for_explicit_handoff", "defer")]
    if pending:
        emit("session_upgrade_pending", count=len(pending), automatic_restart=False,
             reason="use_official_handoff_not_tmux_kill")
    drain = read_object(controller.root / "drain.json")
    if drain and not drain.get("result") and pid_alive(drain.get("pid")):
        emit("drain_running", pid=drain["pid"], target_version=drain.get("target_version"),
             pending=drain.get("pending"), failed=drain.get("failed"))
    elif drain and (drain.get("pending") or drain.get("failed")):
        emit("drain_stopped", result=drain.get("result") or "died", pending=drain.get("pending"),
             failed=drain.get("failed"), restart=DRAIN_START)
    return 3 if unattested else 0


def cmd_unattested(controller: SessionController) -> int:
    """Print one ``{"version", "binary"}`` line per unattested inventory writer."""
    for version, binary in controller.unattested():
        print(json.dumps({"version": version, "binary": binary}), flush=True)
    return 0


def cmd_reanchor(controller: SessionController, wait: float) -> int:
    """Re-anchor workers; exit 1 when any session failed."""
    outcome = controller.reanchor(wait)
    for item in outcome.values():
        if item["result"] == "reanchored":
            emit("session_worker_reanchored", job_id=item["job_id"], same_session=True)
        elif item["result"] == "still_charged_elsewhere":
            emit("processes_still_on_old_anchor", count=item["count"],
                 effect="they keep protected folders only while the old anchor runs; usually background shells")
        else:
            emit("session_reanchor_" + item["result"], job_id=item["job_id"], reason=item.get("reason"))
    return 1 if any(item.get("result") == "failed" for item in outcome.values()) else 0


def cmd_drain(args: argparse.Namespace, cli: ClaudeCLI, controller: SessionController) -> int:
    """Run (or ``--start`` detached) the drainer; exit 1 failed, 3 unattested, 4 still pending."""
    if args.start:
        route = controller.start_drain(args.binary, args.until)
        emit("drain_started", route=route, log=str(controller.root / "drain.log"),
             effect="sessions left behind move as soon as each one is idle")
        if "supervisor_not_anchored" in controller.warnings:
            emit("supervisor_not_anchored", **_NOT_ANCHORED)
        return 0
    if version_tuple(cli.version()) not in controller.known:
        # Same rule as rollout: a session handed to it could never be handed on.
        _attestation_missing(cli)
        private_write(controller.root / "drain.json", {"pid": os.getpid(), "target_version": cli.version(),
                                                       "result": "target_unattested", "finished_at": time.time()})
        return 3
    outcome = controller.drain(args.until, args.binary)
    emit("drain_" + outcome["result"], pending=outcome["pending"], failed=outcome["failed"], at=time.time())
    return 1 if outcome["failed"] else 4 if outcome["pending"] else 0


def cmd_rollout(cli: ClaudeCLI, controller: SessionController, wait: float, force: bool) -> int:
    """Hand off every session; exit 1 failed, 3 unattested, 4 background deferred."""
    if version_tuple(cli.version()) not in controller.known:
        _attestation_missing(cli)
        return 3
    outcome = controller.rollout(wait, force=force)
    if "supervisor_not_anchored" in controller.warnings:
        emit("supervisor_not_anchored", **_NOT_ANCHORED)
    for item in outcome.values():
        if item["result"] == "pruned":
            emit("pinned_binaries_pruned", versions=item["versions"])
        elif item["result"] == "prune_failed":
            emit("pinned_binaries_prune_failed", error=item["error"])
        elif item["result"] == "old_attach_clients":
            emit("old_attach_clients_remaining", pids=item["pids"],
                 effect="handoffs_may_retry; reopen those panes from the menu")
        elif item["result"] == "replaced":
            emit("session_worker_replaced", job_id=item["job_id"], same_session=True, version=item["version"],
                 task_result_delivery="verify_in_session",
                 **({"forced": True, "interrupted": item.get("interrupted")} if item.get("forced") else {}))
        elif item["result"] == "failed":
            emit("session_handoff_failed", job_id=item["job_id"], reason=item["reason"])
        elif item.get("kind") == "background":
            emit("session_handoff_deferred", job_id=item["job_id"], reason=item["reason"])
    interactive = [k for k, v in outcome.items() if v["result"] == "deferred" and v.get("kind") == "interactive"]
    if interactive:
        emit("interactive_sessions_not_transferable", count=len(interactive),
             reason="official_handoff_requires_bg_session")
    return (1 if any(v["result"] == "failed" for v in outcome.values()) else
            4 if any(v["result"] == "deferred" and v.get("kind") == "background" for v in outcome.values()) else 0)


def cmd_bump(controller: SessionController, short: str, force: bool) -> int:
    """Hand off one session (``--force`` after its grace) and report the replaced worker."""
    result = controller.bump(short, force=force)
    emit("session_worker_replaced", job_id=result["job_id"], same_session=True, version=result["target_version"],
         task_result_delivery="verify_in_session",
         **({"forced": True, "interrupted": result.get("interrupted")} if result.get("forced") else {}))
    if "supervisor_not_anchored" in controller.warnings:
        emit("supervisor_not_anchored", **_NOT_ANCHORED)
    return 0


def pinned(args: argparse.Namespace, cli: ClaudeCLI) -> ClaudeCLI:
    """The CLI on a pinned copy of the installed binary (a daemon it starts spawns from that path)."""
    return pin_cli(cli, args.state_dir)[0]


def dispatch(args: argparse.Namespace) -> int:
    """Run one parsed invocation; SessionError propagates to :func:`run`."""
    if not args.binary:
        raise SessionError("claude_not_installed")
    if args.state_dir is None:
        args.state_dir = default_state_dir()
    if args.action == "enter":
        if not args.cwd.is_dir():
            raise SessionError("working_directory_missing")
        os.chdir(args.cwd)
    cli = ClaudeCLI(args.binary, cwd=os.getcwd())
    if args.action == "enter" and args.mode == "resume" and not args.session_id:
        # The picker is an interactive CLI feature; never choose a conversation for the person.
        os.execve(cli.binary, [cli.binary, "--resume"], cli.env)
    if args.action == "respawn":
        from .session_supervisor_respawn import run_respawn
        return run_respawn(args, cli)
    if args.action == "attest":
        from .session_probe import run_probe
        return run_probe(args.binary, args.new_binary, args.state_dir, keep_fixture=args.keep_fixture,
                         record=args.record)
    if args.action not in _READ_ONLY:
        cli = pinned(args, cli)
    controller = controller_for(args, cli, read_only=args.action in _READ_ONLY)
    if args.action == "enter":
        return _cmd_enter(args, cli, controller)
    if args.action == "attach":
        return attach_loop(controller, cli, job_id(args.job), session_id(args.session_id),
                           [*entry_argv(cli.env), *global_flags(args)])
    if args.action == "check":
        return cmd_check(args, cli, controller)
    if args.action == "status":
        print("\n".join(render_status(controller.status())), flush=True)
        return 0
    if args.action == "unattested":
        return cmd_unattested(controller)
    if args.action == "reanchor":
        return cmd_reanchor(controller, args.wait)
    if args.action == "drain":
        return cmd_drain(args, cli, controller)
    if args.action == "rollout":
        return cmd_rollout(cli, controller, args.wait, args.force)
    return cmd_bump(controller, args.job_id, args.force)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse, dispatch and turn a refusal into the ``session_handoff_blocked`` event (exit 1).

    Invalid arguments return argparse's usage status (2) instead of raising.
    """
    os.umask(0o077)
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        return dispatch(args)
    except SessionError as exc:
        emit("session_handoff_blocked", reason=str(exc), **({"said": exc.detail} if exc.detail else {}))
        return 1


def respawn_sessions(argv: Sequence[str] = (), *, wait: float | None = None) -> int:
    """The update-time handoff flow.

    ``argv`` is ``[]``, ``['--check']``, ``['--session', JOB]`` or ``['--reanchor']``.
    """
    return main(["respawn", *argv, *(["--wait", str(wait)] if wait is not None else [])])


def status_main(argv: Sequence[str] | None = None) -> int:
    """Console script entry point for ``claude-status``."""
    return main(["status", *(argv if argv is not None else sys.argv[1:])])


if __name__ == "__main__":
    raise SystemExit(main())
