"""Pure-data plugin contracts for Colab: Claude settings fragment and standalone wrapper manifest.

Nothing in this module performs I/O or imports ``mpclaude`` or ``mpcli``. Both functions
return JSON-serializable declarative dictionaries so ``mpcolab`` works 100% standalone and
plugs into any generic wrapper or ``mpclaude-setup`` purely via data.
"""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import build_wrapper_manifest

MCP_SERVER_NAME = "colab"
MCP_COMMAND = "colab-multi-mcp"
PERMISSION_RULE = f"mcp__{MCP_SERVER_NAME}__*"
KEEPALIVE_SERVICE_SUFFIX = "colab-keepalive"
KEEPALIVE_DEFAULT_LABEL = "org.macos-platform.colab-keepalive"


def claude_settings_fragment() -> dict[str, Any]:
    """Return Colab's declarative Claude Code settings fragment (pure data, no I/O)."""
    return {
        "owner": "colab",
        "title": "Google Colab managed MCP",
        "permissions": {
            "allow": [PERMISSION_RULE],
        },
    }


_CLI_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "colab",
        "entrypoint": "mpcolab.commands:macctl_command",
        "usage": "colab [--no-mcp | --check | uninstall | connect | accounts | validate | auth | "
                 "configure-ssh | create-runtime | --claude-fragment | --wrapper-manifest]",
    },
    {
        "name": "colab-account",
        "entrypoint": "mpcolab.commands:macctl_command",
        "usage": "colab-account [--registry PATH] [list|accounts|validate|connect|configure-ssh|"
                 "create-runtime|import-adc|auth|--claude-fragment|--wrapper-manifest]",
    },
    {
        "name": "colab-keepalive",
        "entrypoint": "mpcolab.commands:macctl_command",
        "usage": "colab-keepalive [install | uninstall | status]",
    },
)

_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "colab",
        "entrypoint": "mpcolab.phases:run_sync_phase",
        "kind": "step",
        "title": "Colab links and permissions",
        "description": "Colab links and permissions",
        "argv": ["colab-account", "sync", "--no-mcp"],
        "when_installed": "colab-account",
        "after": ["python", "claude-mcp"],
        "before": "node",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
    {
        "name": "colab-keepalive",
        "entrypoint": "mpcolab.phases:run_keepalive_phase",
        "kind": "step",
        "title": "Colab keepalive agent",
        "description": "Colab keepalive agent",
        "argv": ["colab-keepalive", "sync", "--profile", "{profile}"],
        "when_installed": "colab-keepalive",
        "after": ["host", "colab"],
        "before": ["services", "restart-stale"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
)

_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "colab": {
        "argv": ["colab-account"],
        "when_installed": "colab-account",
        "description": "Google Colab multi-account runtime and MCP management",
    },
    "colab-account": {
        "argv": ["colab-account"],
        "when_installed": "colab-account",
        "description": "Manage Google Colab account registry and SSH runtimes",
    },
    "colab-keepalive": {
        "argv": ["colab-keepalive"],
        "when_installed": "colab-keepalive",
        "description": "Manage Google Colab runtime keepalive LaunchAgent",
    },
}

_REQUIRES: dict[str, list[str]] = {
    "python": ["colab-multi-mcp>=0.1.0", "colab-cli-mcp>=0.1.0", "google-colab-cli>=0.8.0"],
    "python_overrides": ["mcp>=2.0.0,<3"],
    "python_checks": [
        "from colab_cli.client import Client",
        "from mpcolab.upstream import upstream_server; upstream_server()",
    ],
}

_LAUNCH_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "label": KEEPALIVE_DEFAULT_LABEL,
        "service_suffix": KEEPALIVE_SERVICE_SUFFIX,
        "domain": "gui",
        "program_arguments": ["colab-keepalive", "run"],
        "start_interval": 240,
        "throttle_interval": 30,
        "run_at_load": True,
    },
)

_MANIFEST_SPEC: dict[str, Any] = {
    "name": "colab",
    "package": "mpcolab",
    "description": "Google Colab remote GPU/TPU runtimes and code execution.",
    "binary": "colab-account",
    "module": "mpcolab.account_cli",
    "cli_commands": _CLI_COMMANDS,
    "phases": _PHASES,
    "wrapper_commands": _WRAPPER_COMMANDS,
    "requires": _REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return Colab's declarative standalone wrapper manifest (CLI phases, commands, MCP, keepalive LaunchAgent)."""
    return build_wrapper_manifest(
        **_MANIFEST_SPEC,
        claude_fragment=claude_settings_fragment(),
        extra={
            "mcp_servers": {
                MCP_SERVER_NAME: {
                    "type": "stdio",
                    "command": MCP_COMMAND,
                    "args": [],
                    "env": {},
                    "purpose": "Google Colab remote GPU/TPU runtimes and code execution.",
                }
            },
            "launch_agents": [dict(a) for a in _LAUNCH_AGENTS],
        },
    )
