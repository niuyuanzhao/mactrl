"""Pure-data plugin contracts for Canvas: Claude settings fragment and standalone wrapper manifest."""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import load_packaged_plugin_yaml, project_wrapper_manifest

from . import guard_hook

MCP_SERVER_NAME = "canvas"
MCP_COMMAND = "canvas-mcp"
READ_TOOLS = ("canvas_status", "canvas_get", "canvas_download_file")
WRITE_TOOLS = ("canvas_write", "canvas_upload_file", "canvas_graphql")
READ_TOOL_RULES = tuple(f"mcp__{MCP_SERVER_NAME}__{tool}" for tool in READ_TOOLS)
WRITE_TOOL_RULES = tuple(f"mcp__{MCP_SERVER_NAME}__{tool}" for tool in WRITE_TOOLS)

_WRAPPER_EXTRAS: dict[str, Any] = {
    "name": "canvas",
    "cli_commands": {
        "canvas": {
            "usage": "canvas [sync | --check | status [--verify] | set-token | clear-token | uninstall]"
        }
    },
    "phases": {
        "canvas": {
            "argv": ["canvas-api", "sync", "--no-mcp", "--site-config", "{canvas_site}"],
            "before": "node",
        }
    },
    "requires": {"python": ["canvas-lms-mcp>=0.1.0"]},
}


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
    return project_wrapper_manifest(load_packaged_plugin_yaml("mpcanvas"), extras=_WRAPPER_EXTRAS)
