"""Pure-data plugin contracts for Canvas: Claude settings fragment and standalone wrapper manifest.

Nothing in this module performs I/O or imports ``mpclaude`` or ``mpcli``. Both functions
return JSON-serializable declarative dictionaries so ``mpcanvas`` works 100% standalone and
plugs into any generic wrapper or ``mpclaude-setup`` purely via data.
"""

from __future__ import annotations

from typing import Any

from . import guard_hook

MCP_SERVER_NAME = "canvas"
MCP_COMMAND = "canvas-mcp"
READ_TOOLS = ("canvas_status", "canvas_get", "canvas_download_file")
WRITE_TOOLS = ("canvas_write", "canvas_upload_file", "canvas_graphql")
READ_TOOL_RULES = tuple(f"mcp__{MCP_SERVER_NAME}__{tool}" for tool in READ_TOOLS)
WRITE_TOOL_RULES = tuple(f"mcp__{MCP_SERVER_NAME}__{tool}" for tool in WRITE_TOOLS)


def claude_settings_fragment(command_bin: str = "canvas-guard-hook") -> dict[str, Any]:
    """Return Canvas's declarative Claude Code settings fragment (pure data, no I/O)."""
    return {
        "owner": "canvas",
        "title": "Canvas LMS managed API",
        "hooks": {
            "PreToolUse": {
                "matcher": guard_hook.HOOK_MATCHER,
                "command": command_bin,
                "args": [],
                "timeout": 10.0,
            }
        },
        "markers": [guard_hook.HOOK_MARKER, *guard_hook.LEGACY_HOOK_MARKERS],
        "permissions": {
            "allow": list(READ_TOOL_RULES),
            "ask": list(WRITE_TOOL_RULES),
            "deny": list(guard_hook.DENY_PATH_RULES),
        },
        "labels": {"PreToolUse": "Deny shell reads of the private token store"},
        "why": {
            "PreToolUse": (
                "Read tools are allowed, write tools always ask, and file tools and shell commands "
                "may not read the token directory."
            )
        },
        "risk_off": {"PreToolUse": "Shell commands could read the Canvas token."},
        "confirm_off": True,
    }


def wrapper_manifest() -> dict[str, Any]:
    """Return Canvas's declarative standalone wrapper manifest (CLI phases, commands, MCP entry)."""
    from mpcore.plugin_manifest import build_wrapper_manifest

    return build_wrapper_manifest(
        name="canvas",
        package="mpcanvas",
        description="Canvas LMS managed API; the token stays in a private store; writes ask for approval.",
        binary="canvas-api",
        module="mpcanvas.cli",
        cli_commands=(
            {
                "name": "canvas",
                "entrypoint": "mpcanvas.commands:macctl_command",
                "usage": "canvas [sync | --check | status [--verify] | set-token | clear-token | uninstall]",
            },
        ),
        phases=(
            {
                "name": "canvas",
                "entrypoint": "mpcanvas.phases:run_phase",
                "kind": "step",
                "title": "Canvas MCP and CLI",
                "description": "Canvas MCP and CLI",
                "argv": ["canvas-api", "sync", "--no-mcp", "--site-config", "{canvas_site}"],
                "when_installed": "canvas-api",
                "after": ["python", "claude-mcp", "colab"],
                "before": "node",
                "dry_run_args": ["--dry-run"],
                "json_args": ["--json"],
            },
        ),
        wrapper_commands={
            "canvas": {
                "argv": ["canvas-api"],
                "when_installed": "canvas-api",
                "description": "Managed Canvas LMS CLI, settings sync, and token store",
            },
        },
        requires={"python": ["canvas-lms-mcp>=0.1.0"]},
        claude_fragment=claude_settings_fragment(),
        extra={
            "mcp_servers": {
                MCP_SERVER_NAME: {
                    "type": "stdio",
                    "command": MCP_COMMAND,
                    "args": [],
                    "env": {},
                    "purpose": "Canvas LMS managed API; the token stays in a private store; writes ask for approval.",
                }
            }
        },
    )
