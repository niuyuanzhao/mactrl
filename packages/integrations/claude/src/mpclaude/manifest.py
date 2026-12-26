"""Pure-data standalone wrapper manifest for ``mpclaude`` (Claude Code settings, MCP, session supervisor)."""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import load_packaged_plugin_yaml, project_wrapper_manifest

YOLONOT_SERVICE_SUFFIX = "yolonot-keep-approvals"
YOLONOT_DEFAULT_LABEL = "org.macos-platform.yolonot-keep-approvals"

_CLAUDE_ENV: dict[str, str] = {
    "MPCLAUDE_SETTINGS": "{claude_settings}",
    "MACTRL_STATE_DIR": "{state_dir}",
}

_WRAPPER_EXTRAS: dict[str, Any] = {
    "name": "claude",
    "cli_commands": {
        "claude-mcp": {"usage": "claude-mcp [install | uninstall | list]"},
        "claude-md": {"usage": "claude-md [--check | --uninstall]"},
        "claude-knowledge": {"usage": "claude-knowledge [--check]"},
        "claude-keybindings": {"usage": "claude-keybindings [flags]"},
        "model-drift": {"usage": "model-drift [flags]"},
        "claude-status": {"usage": "claude-status"},
        "claude-respawn": {"usage": "claude-respawn [--check] [--session ID] [--reanchor]"},
        "yolonot": {"usage": "yolonot [install | uninstall | --json]"},
    },
    "phases": {
        "claude-mcp": {"after": "python", "before": "node", "env": dict(_CLAUDE_ENV)},
        "claude-md": {
            "argv": ["mpclaude-setup", "claude-md", "--source", "{claude_md_source}"],
            "after": "tmux",
            "before": "host",
            "env": dict(_CLAUDE_ENV),
        },
        "claude-subagents": {"after": "claude-md", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-env": {"after": "claude-subagents", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-artifact-optout": {"after": "claude-subagents", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-knowledge": {"after": "claude-artifact-optout", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-kill-guard": {"after": "claude-knowledge", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-explain-hook": {"after": "claude-kill-guard", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-client": {"env": dict(_CLAUDE_ENV)},
        "claude-client-retry": {"env": dict(_CLAUDE_ENV)},
        "model-drift": {"kind": "check", "before": "host", "env": dict(_CLAUDE_ENV)},
        "claude-keybindings": {"kind": "check", "after": "model-drift", "before": "host", "env": dict(_CLAUDE_ENV)},
    },
    "commands": {
        name: {
            **({"argv": ["mpclaude-setup", "claude-md", "--source", "{claude_md_source}"]}
               if name == "claude-md" else {}),
            "env": dict(_CLAUDE_ENV),
        }
        for name in (
            "claude-mcp", "claude-md", "claude-auto-mode", "claude-subagents", "claude-env", "claude-knowledge",
            "claude-keybindings", "claude-bg-isolation", "claude-autoupdater", "claude-deeplink",
            "claude-feedback-optout", "claude-artifact-optout", "claude-status", "claude-request-timeout",
            "claude-gateway-hints", "claude-gateway-egress", "model-drift", "claude-notify", "claude-explain-hook",
            "claude-icloud-hook", "claude-voice-hook", "claude-kill-guard", "claude-respawn", "yolonot",
        )
    },
    "requires": {"python": ["claude-code-kit>=0.1.0"]},
    "launch_agents": (
        {
            "label": YOLONOT_DEFAULT_LABEL,
            "service_suffix": YOLONOT_SERVICE_SUFFIX,
            "domain": "gui",
            "program_arguments": ["mpclaude-yolonot-approvals"],
            "run_at_load": True,
        },
    ),
}


def wrapper_manifest() -> dict[str, Any]:
    """Return ``mpclaude``'s declarative standalone wrapper manifest (schema_version: 1)."""
    return project_wrapper_manifest(load_packaged_plugin_yaml("mpclaude"), extras=_WRAPPER_EXTRAS)
