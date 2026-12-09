"""Pure-data standalone wrapper manifest for ``mpclaude`` (Claude Code settings, MCP, session supervisor).

Nothing in this module performs I/O or imports external packages. ``wrapper_manifest()``
returns a JSON-serializable schema_version 1 dictionary so ``mpclaude`` plugs into any
generic wrapper via ``mpclaude-setup --wrapper-manifest``.
"""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import build_wrapper_manifest

YOLONOT_SERVICE_SUFFIX = "yolonot-keep-approvals"
YOLONOT_DEFAULT_LABEL = "org.macos-platform.yolonot-keep-approvals"

_CLI_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "claude-mcp",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-mcp [install | uninstall | list]",
    },
    {
        "name": "claude-md",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-md [--check | --uninstall]",
    },
    {
        "name": "claude-knowledge",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-knowledge [--check]",
    },
    {
        "name": "claude-keybindings",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-keybindings [flags]",
    },
    {
        "name": "model-drift",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "model-drift [flags]",
    },
    {
        "name": "claude-status",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-status",
    },
    {
        "name": "claude-migrate-legacy",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-migrate-legacy [--dry-run] [--json]",
    },
    {
        "name": "claude-respawn",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "claude-respawn [--check] [--session ID] [--reanchor]",
    },
    {
        "name": "yolonot",
        "entrypoint": "mpclaude.commands:macctl_command",
        "usage": "yolonot [install | uninstall | --json]",
    },
)

_CLAUDE_ENV: dict[str, str] = {
    "MPCLAUDE_SETTINGS": "{claude_settings}",
    "MACTRL_STATE_DIR": "{state_dir}",
}

_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["fzf", "gh", "ripgrep", "tmux"],
    "brew_casks": ["claude-code@latest"],
    "python": ["claude-code-kit>=0.1.0"],
}

_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "claude-mcp",
        "entrypoint": "mpclaude.phases:run_mcp_phase",
        "kind": "step",
        "title": "User-scope MCP servers",
        "description": "Register user-scope MCP servers",
        "argv": ["mpclaude-mcp", "sync"],
        "when_installed": "mpclaude-mcp",
        "after": "python",
        "before": "node",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-md",
        "entrypoint": "mpclaude.phases:run_claude_md_phase",
        "kind": "step",
        "title": "Global CLAUDE.md import block",
        "description": "Global CLAUDE.md import block and claude-select tools",
        "argv": ["mpclaude-setup", "claude-md", "--source", "{claude_md_source}"],
        "when_installed": "mpclaude-setup",
        "after": "tmux",
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-subagents",
        "entrypoint": "mpclaude.phases:run_subagents_phase",
        "kind": "step",
        "title": "Subagent routing settings",
        "description": "Subagent routing env and retired symlink cleanup",
        "argv": ["mpclaude-setup", "apply", "--only", "subagent-routing"],
        "when_installed": "mpclaude-setup",
        "after": "claude-md",
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-artifact-optout",
        "entrypoint": "mpclaude.phases:run_artifact_optout_phase",
        "kind": "step",
        "title": "Artifact tool opt-out",
        "description": "Artifact tool opt-out",
        "argv": ["mpclaude-setup", "apply", "--only", "artifact-optout"],
        "when_installed": "mpclaude-setup",
        "after": "claude-subagents",
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-knowledge",
        "entrypoint": "mpclaude.phases:run_knowledge_phase",
        "kind": "step",
        "title": "Knowledge vault location",
        "description": "Knowledge vault location and iCloud Keep Downloaded",
        "argv": ["mpclaude-setup", "knowledge"],
        "when_installed": "mpclaude-setup",
        "after": "claude-artifact-optout",
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-kill-guard",
        "entrypoint": "mpclaude.phases:run_kill_guard_phase",
        "kind": "step",
        "title": "Process-kill guard hook",
        "description": "Process-kill guard hook and deny rules",
        "argv": ["mpclaude-setup", "apply", "--only", "kill-guard"],
        "when_installed": "mpclaude-setup",
        "after": "claude-knowledge",
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-explain-hook",
        "entrypoint": "mpclaude.phases:run_explain_hook_phase",
        "kind": "step",
        "title": "Concept explanation handoff hook",
        "description": "Concept explanation handoff PreToolUse hook and host HMAC key",
        "argv": ["mpclaude-setup", "apply", "--only", "concept-explain"],
        "when_installed": "mpclaude-setup",
        "after": "claude-kill-guard",
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-client",
        "entrypoint": "mpclaude.phases:run_client_phase",
        "kind": "client",
        "title": "Claude Code session handoff rollout",
        "description": "Claude Code session handoff rollout before CPA fingerprint tightens",
        "argv": ["claude-session-supervisor", "respawn"],
        "when_installed": "claude-session-supervisor",
        "after": ["services", "cpa-session"],
        "before": ["cpa-fingerprint", "restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-client-retry",
        "entrypoint": "mpclaude.phases:run_client_phase",
        "kind": "client",
        "title": "Claude Code session handoff retry",
        "description": "Retry Claude Code session handoff after CPA fingerprint if initial attempt failed",
        "argv": ["claude-session-supervisor", "respawn", "--retry-only"],
        "when_installed": "claude-session-supervisor",
        "after": ["claude-client", "cpa-fingerprint"],
        "before": ["cpa-sweep-leftovers", "restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "model-drift",
        "entrypoint": "mpclaude.phases:run_model_drift_check",
        "kind": "check",
        "title": "Model and route drift audit",
        "description": "Read-only model/route drift audit",
        "argv": ["mpclaude-audit", "model-drift"],
        "when_installed": "mpclaude-audit",
        "after": ["claude-explain-hook", "vpnbox-check", "ssh"],
        "before": "host",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
    {
        "name": "claude-keybindings",
        "entrypoint": "mpclaude.phases:run_keybindings_check",
        "kind": "check",
        "title": "Claude keybindings audit",
        "description": "Read-only Claude keybindings audit",
        "argv": ["mpclaude-audit", "keybindings"],
        "when_installed": "mpclaude-audit",
        "after": "model-drift",
        "before": "host",
        "dry_run_args": [],
        "json_args": ["--json"],
        "env": dict(_CLAUDE_ENV),
    },
)

_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "claude-mcp": {
        "argv": ["mpclaude-mcp"],
        "when_installed": "mpclaude-mcp",
        "description": "Register user-scope MCP servers",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-md": {
        "argv": ["mpclaude-setup", "claude-md", "--source", "{claude_md_source}"],
        "when_installed": "mpclaude-setup",
        "description": "Global CLAUDE.md import block and claude-select tools",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-auto-mode": {
        "argv": ["mpclaude-setup", "manage", "auto-mode-bridge"],
        "when_installed": "mpclaude-setup",
        "description": "Auto-mode bridge hook settings",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-subagents": {
        "argv": ["mpclaude-setup", "manage", "subagent-routing"],
        "when_installed": "mpclaude-setup",
        "description": "Subagent routing env and retired symlink cleanup",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-knowledge": {
        "argv": ["mpclaude-setup", "knowledge"],
        "when_installed": "mpclaude-setup",
        "description": "Knowledge vault location and iCloud Keep Downloaded",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-keybindings": {
        "argv": ["mpclaude-audit", "keybindings"],
        "when_installed": "mpclaude-audit",
        "description": "Read-only Claude keybindings audit",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-bg-isolation": {
        "argv": ["mpclaude-setup", "manage", "bg-isolation"],
        "when_installed": "mpclaude-setup",
        "description": "Background session isolation opt-out",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-autoupdater": {
        "argv": ["mpclaude-setup", "manage", "autoupdater"],
        "when_installed": "mpclaude-setup",
        "description": "Auto-updater opt-out and native shadow cleanup",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-deeplink": {
        "argv": ["mpclaude-setup", "manage", "deeplink"],
        "when_installed": "mpclaude-setup",
        "description": "Deep-link URL handler opt-out",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-feedback-optout": {
        "argv": ["mpclaude-setup", "manage", "feedback-optout"],
        "when_installed": "mpclaude-setup",
        "description": "Feedback survey and telemetry opt-out",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-artifact-optout": {
        "argv": ["mpclaude-setup", "manage", "artifact-optout"],
        "when_installed": "mpclaude-setup",
        "description": "Artifact tool opt-out",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-status": {
        "argv": ["claude-session-supervisor", "status"],
        "when_installed": "claude-session-supervisor",
        "description": "Claude Code supervised session status",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-request-timeout": {
        "argv": ["mpclaude-setup", "manage", "request-timeout"],
        "when_installed": "mpclaude-setup",
        "description": "Claude Code API request timeout settings",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-gateway-hints": {
        "argv": ["mpclaude-setup", "manage", "gateway-hints"],
        "when_installed": "mpclaude-setup",
        "description": "Gateway routing hint settings",
        "env": dict(_CLAUDE_ENV),
    },
    "model-drift": {
        "argv": ["mpclaude-audit", "model-drift"],
        "when_installed": "mpclaude-audit",
        "description": "Read-only model/route drift audit",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-notify": {
        "argv": ["mpclaude-setup", "manage", "notify"],
        "when_installed": "mpclaude-setup",
        "description": "Push notification hooks for Claude Code",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-explain-hook": {
        "argv": ["mpclaude-setup", "manage", "concept-explain"],
        "when_installed": "mpclaude-setup",
        "description": "Concept explanation handoff hook",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-icloud-hook": {
        "argv": ["mpclaude-setup", "manage", "icloud"],
        "when_installed": "mpclaude-setup",
        "description": "iCloud dataless read guard hook",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-voice-hook": {
        "argv": ["mpclaude-setup", "manage", "voice"],
        "when_installed": "mpclaude-setup",
        "description": "Voice input hook for Claude Code",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-kill-guard": {
        "argv": ["mpclaude-setup", "manage", "kill-guard"],
        "when_installed": "mpclaude-setup",
        "description": "Process-kill guard hook and deny rules",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-migrate-legacy": {
        "argv": ["mpclaude-setup", "migrate-legacy"],
        "when_installed": "mpclaude-setup",
        "description": "Migrate legacy Claude Code state into platform state dir",
        "env": dict(_CLAUDE_ENV),
    },
    "claude-respawn": {
        "argv": ["claude-session-supervisor", "respawn"],
        "when_installed": "claude-session-supervisor",
        "description": "Supervised Claude Code session respawn and handoff",
        "env": dict(_CLAUDE_ENV),
    },
    "yolonot": {
        "argv": ["mpclaude-setup", "yolonot"],
        "when_installed": "mpclaude-setup",
        "description": "Manage yolonot-keep-approvals LaunchAgent or prune denied session markers",
        "env": dict(_CLAUDE_ENV),
    },
}

_LAUNCH_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "label": YOLONOT_DEFAULT_LABEL,
        "service_suffix": YOLONOT_SERVICE_SUFFIX,
        "domain": "gui",
        "program_arguments": ["mpclaude-yolonot-approvals"],
        "run_at_load": True,
    },
)


_MANIFEST_SPEC: dict[str, Any] = {
    "name": "claude",
    "package": "mpclaude",
    "description": "Claude Code managed settings, hooks, MCP registry, tmux selector, and session supervisor.",
    "binary": "mpclaude-setup",
    "module": "mpclaude.claude_setup",
    "cli_commands": _CLI_COMMANDS,
    "phases": _PHASES,
    "wrapper_commands": _WRAPPER_COMMANDS,
    "requires": _REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return ``mpclaude``'s declarative standalone wrapper manifest (schema_version: 1)."""
    return build_wrapper_manifest(**_MANIFEST_SPEC, extra={"launch_agents": [dict(a) for a in _LAUNCH_AGENTS]})
