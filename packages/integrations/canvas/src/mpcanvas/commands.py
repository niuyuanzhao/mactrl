"""Standalone Canvas command dispatcher: ``macctl_command(profile, name, argv)``.

Zero dependency on ``mpclaude``. Delegates API subcommands to :mod:`mpcanvas.cli`, reconciles
the user-scope ``canvas`` MCP entry via ``claude mcp`` (or an optional injected callback), and
emits/applies Canvas's declarative Claude settings fragment.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from typing import Any

from . import cli
from .manifest import claude_settings_fragment, wrapper_manifest
from .phases import ApplyFragmentFn, McpSyncFn, run_phase, sync_mcp_entry

API_MODES = frozenset({"set-token", "clear-token", "status", "get", "write", "download", "upload", "graphql",
                       "sessionless-launch"})


def macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    mcp_sync: McpSyncFn | None = None,
    apply_fragment: ApplyFragmentFn | None = None,
) -> int:
    """``canvas [sync | --check | status | set-token | clear-token | API... | --claude-fragment | --wrapper-manifest | uninstall]``."""
    if name != "canvas":
        print(f"Unknown Canvas command: {name}", file=sys.stderr)
        return 2
    args = list(argv)
    mode = args[0] if args else "sync"
    if mode == "--claude-fragment":
        print(json.dumps(claude_settings_fragment(), ensure_ascii=False, indent=2))
        return 0
    if mode == "--wrapper-manifest":
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    if mode in API_MODES:
        return cli.main(args)
    if mode in ("sync", "--check"):
        sync_fn = mcp_sync or (lambda _spec, check, uninstall: sync_mcp_entry(check=check, uninstall=uninstall))
        result = run_phase(profile, dry_run=mode == "--check", mcp_sync=sync_fn, apply_fragment=apply_fragment)
        for line in result.get("actions", []):
            print(line)
        for line in result.get("warnings", []):
            print(line, file=sys.stderr)
        if result["status"] == "failed":
            print(f"canvas: {result.get('message', '')}", file=sys.stderr)
            return 1
        return int(mode == "--check" and result["status"] == "changed")
    if mode == "uninstall":
        if mcp_sync is not None:
            status, messages = mcp_sync({}, False, True)
        else:
            status, messages = sync_mcp_entry(uninstall=True)
        for line in messages:
            print(f"canvas: {line}", file=sys.stderr)
        frag_rc = 0
        if apply_fragment is not None:
            res = apply_fragment(claude_settings_fragment(), False, True)
            for line in res.get("actions", []):
                print(line)
            if res.get("status") == "failed":
                print(f"canvas: {res.get('message', '')}", file=sys.stderr)
                frag_rc = 1
        return frag_rc or int(status == "failed")
    print("usage: canvas [sync | --check | status [--verify] | set-token | clear-token | "
          "--claude-fragment | --wrapper-manifest | uninstall]", file=sys.stderr)
    return 2
