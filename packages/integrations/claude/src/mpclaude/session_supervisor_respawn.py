"""The update-time handoff flow (``claude-session-supervisor respawn``).

Official background handoff only; an interactive pane is never killed or rebuilt.

* default: recycle the Workspace explainer's native session, attest every inventory
  writer in use that lacks an attestation (isolated probe), roll every background
  session onto the installed binary (bounded wait, then forced with a notice), then
  re-anchor workers charged elsewhere. Exit 1 failed, 3 unattested, 4 deferred.
* ``--check`` (or ``CLAUDE_RESPAWN_DRY_RUN``): read-only unattested-writer scan plus check
  (never launches attestation probes or writes state/logs).
* ``--session JOB``: forced official respawn of one background session.
* ``--reanchor``: re-anchoring only.

A missing attestation is an unfinished migration, never a success. The flow does not
start the drainer; ``drain --start`` does.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from mpcore.process import run_argv

from .claude_profile import DEFAULT_WORKSPACE_URL
from .session_supervisor_claude import ClaudeCLI
from .session_supervisor_host import entry_argv
from .session_supervisor_state import SessionError, emit, version_tuple

_DEFAULT_WAIT_S = 30.0
_REANCHOR_AFTER_ROLLOUT_S = 10.0
_REANCHOR_ONLY_S = 30.0
_PROBE_TIMEOUT_S = 900
_PROBE_SUMMARY_RE = re.compile(r'^(attested_inventory_writer|\{"same_session")')
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
RECYCLE_PATH = "/api/explain/runtime/recycle"


def _step(action, *arguments) -> int:
    """Run one flow step; a failure is reported like a standalone command (exit 1) and the flow goes on.

    Each step used to be its own process, so an unexpected error in the rollout never
    skipped the re-anchoring after it; it is reported here with its type and message.
    """
    try:
        return action(*arguments)
    except SessionError as exc:
        emit("session_handoff_blocked", reason=str(exc), **({"said": exc.detail} if exc.detail else {}))
    except Exception as exc:  # noqa: BLE001 - reported, then the next step runs
        emit("session_handoff_blocked", reason="unexpected_error", said=f"{type(exc).__name__}: {exc}"[:400])
    return 1


def recycle_explainer(workspace_url: str, wait: float, *, transport: httpx.BaseTransport | None = None) -> bool:
    """Ask the Workspace explainer to end its interactive native session before the rollout.

    Loopback only. An unreachable Workspace is reported and does not fail the flow.
    """
    url = workspace_url.rstrip("/") + RECYCLE_PATH
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in _LOOPBACK:
        emit("explainer_recycle_refused", url=url, reason="non_loopback_url")
        return False
    try:
        with httpx.Client(transport=transport, timeout=wait + 5, trust_env=False) as client:
            response = client.post(url, json={"wait_seconds": wait})
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        emit("explainer_recycle_unavailable", url=url, reason=type(exc).__name__)
        return False
    emit("explainer_recycled", recycled=bool(isinstance(body, dict) and body.get("recycled")),
         waited_for_turn=bool(isinstance(body, dict) and body.get("waited_for_turn")))
    return True


def attest_binary(binary: str, state_dir: Path, env: dict[str, str]) -> bool:
    """Run the isolated attestation probe for one binary; its full output goes to a private log."""
    result = run_argv([binary, "--version"], timeout=15, env=env)
    words = result.stdout.decode("utf-8", "replace").split()
    try:
        version = words[0] if words and version_tuple(words[0]) else "unknown"
    except SessionError:
        version = "unknown"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    log = state_dir / f"attest-{version}.log"
    probe = run_argv([*entry_argv(env), "--binary", binary, "--state-dir", str(state_dir), "attest", "--record"],
                     timeout=_PROBE_TIMEOUT_S, env=env, max_output_bytes=8 * 1024 * 1024)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(probe.stdout + probe.stderr)
    os.chmod(log, 0o600)
    if not probe.timed_out and probe.returncode == 0:
        for line in probe.stdout.decode("utf-8", "replace").splitlines():
            if _PROBE_SUMMARY_RE.match(line):
                print(line, flush=True)
        return True
    print(json.dumps({"event": "inventory_attestation_failed", "version": version, "log": str(log)}), flush=True)
    return False


def report_unattested(args: argparse.Namespace, cli: ClaudeCLI, controller: object | None = None) -> list[tuple[str, str]]:
    """Report unattested inventory writers read-only without launching probes or writing logs/state."""
    from .session_supervisor import controller_for
    ctrl = controller_for(args, cli, read_only=True) if controller is None else controller
    unattested_fn = getattr(ctrl, "unattested", None)
    if not callable(unattested_fn):
        return []
    try:
        writers = list(unattested_fn())
    except SessionError as exc:
        emit("inventory_attestation_scan_failed", reason=str(exc))
        return []
    for version, binary in writers:
        emit("inventory_attestation_needed", version=version, binary=binary)
    return writers


def attest_missing(args: argparse.Namespace, cli: ClaudeCLI) -> None:
    """Attest every inventory writer a handoff will read: installed, daemon's and each worker's binary."""
    from .session_supervisor import controller_for
    try:
        writers = controller_for(args, cli).unattested()
    except SessionError as exc:
        emit("inventory_attestation_scan_failed", reason=str(exc))
        return
    for _version, binary in writers:
        if os.access(binary, os.X_OK):
            attest_binary(binary, args.state_dir, cli.env)


def _retry_flag_path(args: argparse.Namespace) -> Path:
    explicit = getattr(args, "retry_state_file", None)
    if explicit is not None:
        return Path(explicit).expanduser()
    return Path(args.state_dir) / "claude-client-retry.flag"


def _write_retry_flag(flag_path: Path, rc: int) -> None:
    flag_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flag_path.write_text(json.dumps({"rc": int(rc)}) + "\n", encoding="utf-8")


def _clear_retry_flag(flag_path: Path) -> None:
    try:
        flag_path.unlink()
    except FileNotFoundError:
        pass


def run_respawn(args: argparse.Namespace, cli: ClaudeCLI) -> int:
    """Run the respawn flow selected by ``args``; see the module docstring for exit codes."""
    from .claude_setup import sync_respawn_optouts
    from .session_supervisor import cmd_bump, cmd_check, cmd_reanchor, cmd_rollout, controller_for, pinned

    env = os.environ
    retry_flag = _retry_flag_path(args)
    retry_only = bool(getattr(args, "retry_only", False))
    if retry_only:
        if args.check or env.get("CLAUDE_RESPAWN_DRY_RUN"):
            if not retry_flag.exists():
                print(json.dumps({"status": "skipped", "message": "no retry needed", "actions": [], "warnings": []}),
                      flush=True)
            else:
                print(json.dumps({"status": "changed", "message": "retry flag present; would retry respawn",
                                  "actions": ["would retry session handoff"], "warnings": []}), flush=True)
            return 0
        if not retry_flag.exists():
            print(json.dumps({"status": "skipped", "message": "no retry needed", "actions": [], "warnings": []}),
                  flush=True)
            return 0
        _clear_retry_flag(retry_flag)

    if args.check or env.get("CLAUDE_RESPAWN_DRY_RUN"):
        sync_respawn_optouts(check=True)

        def check_flow() -> int:
            controller = controller_for(args, cli, read_only=True)
            report_unattested(args, cli, controller)
            return cmd_check(args, cli, controller)

        return _step(check_flow)
    if args.session:
        return _step(lambda: cmd_bump(controller_for(args, pinned(args, cli)), args.session, True))
    if args.reanchor:
        return _step(lambda: cmd_reanchor(controller_for(args, pinned(args, cli)), _REANCHOR_ONLY_S))
    sync_respawn_optouts(check=False)
    wait = args.wait if args.wait is not None else float(env.get("CLAUDE_RESPAWN_WAIT") or _DEFAULT_WAIT_S)
    recycle_explainer(args.workspace_url or env.get("MPCLAUDE_WORKSPACE_URL") or DEFAULT_WORKSPACE_URL, wait)
    attest_missing(args, cli)

    def rollout() -> int:
        current = pinned(args, cli)
        return cmd_rollout(current, controller_for(args, current), wait, True)

    rc = _step(rollout)
    # A rollout moves the workers it replaces into the anchored tree; workers already on
    # the target version but charged to another anchor move here (no-op otherwise).
    if _step(lambda: cmd_reanchor(controller_for(args, pinned(args, cli)), _REANCHOR_AFTER_ROLLOUT_S)):
        rc = 1
    if not retry_only:
        if rc != 0:
            _write_retry_flag(retry_flag, rc)
        else:
            _clear_retry_flag(retry_flag)
    return rc
