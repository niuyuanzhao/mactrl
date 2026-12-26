"""Pure-data plugin contracts for Colab: Claude settings fragment and standalone wrapper manifest."""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import load_packaged_plugin_yaml, project_wrapper_manifest

MCP_SERVER_NAME = "colab"
MCP_COMMAND = "colab-multi-mcp"
PERMISSION_RULE = f"mcp__{MCP_SERVER_NAME}__*"
KEEPALIVE_SERVICE_SUFFIX = "colab-keepalive"
KEEPALIVE_DEFAULT_LABEL = "org.macos-platform.colab-keepalive"

_WRAPPER_EXTRAS: dict[str, Any] = {
    "name": "colab",
    "cli_commands": {
        "colab": {
            "usage": (
                "colab [--no-mcp | --check | uninstall | connect | accounts | validate | auth | "
                "configure-ssh | create-runtime | --claude-fragment | --wrapper-manifest]"
            )
        },
        "colab-account": {
            "usage": (
                "colab-account [--registry PATH] [list|accounts|validate|connect|configure-ssh|"
                "remove --slot N [--default M]|create-runtime|import-adc|auth|"
                "--claude-fragment|--wrapper-manifest]"
            )
        },
        "colab-keepalive": {"usage": "colab-keepalive [install | uninstall | status]"},
    },
    "phases": {"colab": {"before": "node"}},
    "requires": {
        "python": ["colab-multi-mcp>=0.1.0", "colab-cli-mcp>=0.1.0", "google-colab-cli>=0.8.0"],
    },
    "launch_agents": (
        {
            "label": KEEPALIVE_DEFAULT_LABEL,
            "service_suffix": KEEPALIVE_SERVICE_SUFFIX,
            "domain": "gui",
            "program_arguments": ["colab-keepalive", "run"],
            "start_interval": 240,
            "throttle_interval": 30,
            "run_at_load": True,
        },
    ),
}


def claude_settings_fragment() -> dict[str, Any]:
    """Return Colab's declarative Claude Code settings fragment (pure data, no I/O)."""
    return {
        "owner": "colab",
        "title": "Google Colab managed MCP",
        "permissions": {"allow": [PERMISSION_RULE]},
    }


def wrapper_manifest() -> dict[str, Any]:
    """Return Colab's declarative standalone wrapper manifest (CLI phases, commands, MCP, keepalive LaunchAgent)."""
    return project_wrapper_manifest(load_packaged_plugin_yaml("mpcolab"), extras=_WRAPPER_EXTRAS)
