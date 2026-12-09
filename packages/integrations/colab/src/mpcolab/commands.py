"""Standalone Colab commands (``colab|colab-account|colab-keepalive``): ``macctl_command(profile, name, argv)``.

Zero dependency on ``mpclaude``. Uses Colab's own slot manager, keepalive LaunchAgent helpers
built on ``mpcore.launchd``, native ``claude mcp`` reconciliation (or injected callbacks), and
Colab's declarative Claude settings fragment.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from typing import Any

from . import account_cli, keepalive_cli
from .manifest import claude_settings_fragment, wrapper_manifest
from .phases import (
    ApplyFragmentFn,
    McpSyncFn,
    check_registry,
    install_keepalive_service,
    sync_mcp_entry,
    uninstall_keepalive_service,
)

ACCOUNT_MODES = frozenset({"connect", "accounts", "validate", "auth", "configure-ssh", "create-runtime"})


def _keepalive_service_command(profile: Any, action: str, *, runner: Any = None) -> int:
    try:
        status, message = (uninstall_keepalive_service if action == "uninstall" else install_keepalive_service)(
            profile, runner=runner
        )
    except LookupError as exc:
        status, message = "failed", str(exc)
    print(message, file=sys.stderr if status in ("failed", "missing") else sys.stdout)
    return {"failed": 1, "missing": 2}.get(status, 0)


def _sync(
    profile: Any,
    *,
    mcp: bool,
    check: bool = False,
    uninstall: bool = False,
    mcp_sync: McpSyncFn | None = None,
    apply_fragment: ApplyFragmentFn | None = None,
) -> int:
    _ = profile
    rc = 0
    if not uninstall:
        reg_status, reg_message = check_registry()
        if reg_status == "invalid":
            print(f"colab: {reg_message}", file=sys.stderr)
            if not check:
                return 1
            rc = 1
    if mcp:
        if mcp_sync is not None:
            status, messages = mcp_sync({}, check, uninstall)
        else:
            status, messages = sync_mcp_entry(check=check, uninstall=uninstall)
        for line in messages:
            print(f"colab: {line}", file=sys.stderr)
        rc = rc or int(status == "failed" or (check and status == "changed"))
    if apply_fragment is not None:
        result = apply_fragment(claude_settings_fragment(), check, uninstall)
        for line in result.get("actions", []):
            print(line)
        if result.get("status") == "failed":
            print(f"colab: {result.get('message', '')}", file=sys.stderr)
            return 1
        rc = rc or int(check and result.get("status") == "changed")
    return rc


def macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    mcp_sync: McpSyncFn | None = None,
    apply_fragment: ApplyFragmentFn | None = None,
    runner: Any = None,
) -> int:
    """Run one standalone Colab command with its remaining arguments; return the exit code."""
    args = list(argv)
    if name == "colab-account":
        return account_cli.main(args)
    if name == "colab-keepalive":
        mode = args[0] if args else "install"
        if mode == "status":
            return keepalive_cli.main(["status"])
        if mode in ("install", "uninstall"):
            return _keepalive_service_command(profile, mode, runner=runner)
        print("usage: colab-keepalive [install | uninstall | status]", file=sys.stderr)
        return 2
    if name == "colab":
        mode = args[0] if args else "sync"
        if mode == "--claude-fragment":
            print(json.dumps(claude_settings_fragment(), ensure_ascii=False, indent=2))
            return 0
        if mode == "--wrapper-manifest":
            print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
            return 0
        if mode in ACCOUNT_MODES:
            return account_cli.main(args)
        if mode in ("sync", "--no-mcp"):
            return _sync(profile, mcp=mode == "sync", mcp_sync=mcp_sync, apply_fragment=apply_fragment)
        if mode == "--check":
            return _sync(profile, mcp=True, check=True, mcp_sync=mcp_sync, apply_fragment=apply_fragment)
        if mode == "uninstall":
            return _sync(profile, mcp=True, uninstall=True, mcp_sync=mcp_sync, apply_fragment=apply_fragment)
        print("usage: colab [--no-mcp | --check | uninstall | connect | accounts | validate | auth | "
              "configure-ssh | create-runtime | --claude-fragment | --wrapper-manifest]", file=sys.stderr)
        return 2
    print(f"Unknown Colab command: {name}", file=sys.stderr)
    return 2
