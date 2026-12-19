"""Pure-data standalone wrapper manifest for ``mpgateway`` (UniClaudeProxy + CPA operations).

Nothing in this module performs I/O or imports external packages. ``wrapper_manifest()``
returns a JSON-serializable schema_version 1 dictionary so ``mpgateway`` works standalone
and plugs into any generic wrapper via ``ucp-ctl --wrapper-manifest`` or
``python -m mpgateway --wrapper-manifest``.
"""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import build_wrapper_manifest

CPA_OVERRIDES_SERVICE_SUFFIX = "cpa-overrides"
CPA_OVERRIDES_DEFAULT_LABEL = "org.macos-platform.cpa-overrides"

_CLI_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "claude-features",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] [--settings-dir PATH] claude-features [--check] [--binary PATH] [--file PATH] [--skip-gate]",
    },
    {
        "name": "agy-features",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] [--settings-dir PATH] agy-features [--check] [--desktop PATH] [--cli PATH] [--cpa PATH] [--file PATH] [--skip-gate]",
    },
    {
        "name": "agy-gate",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] [--settings-dir PATH] agy-gate [--json] [--quiet-ok]",
    },
    {
        "name": "codex-features",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] [--settings-dir PATH] codex-features [--check] [--binary PATH] [--file PATH]",
    },
    {
        "name": "model-context",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] [--settings-dir PATH] model-context [--check] [--binary PATH] [--file PATH]",
    },
    {
        "name": "cpa",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] cpa [fingerprint [--no-restart] [--dry-run] | --no-restart | --dry-run | ...]",
    },
    {
        "name": "cpa-session",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] cpa-session [--config PATH] [--check]",
    },
    {
        "name": "cpa-overrides",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] cpa-overrides [install | uninstall | status | --check | --dry-run | --json | --agent]",
    },
    {
        "name": "cpa-sweep-leftovers",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] cpa-sweep-leftovers [--auth-dir PATH] [--check | --dry-run]",
    },
    {
        "name": "cpa-keys",
        "entrypoint": "mpgateway.commands:macctl_command",
        "usage": "ucp-ctl [--profile PATH] cpa-keys {openai|claude|aistudio|gemini-web|vertex|wire-vertex-routes} [flags]",
    },
)

_CPA_ENV: dict[str, str] = {"MPGATEWAY_CPA_SETTINGS": "{cpa_settings}"}

_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["cliproxyapi"],
    "brew_restart_service": ["cliproxyapi"],
    "python": ["uniclaudeproxy>=0.1.0"],
}

_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "claude-features",
        "entrypoint": "mpgateway.features:run_claude_features_phase",
        "kind": "step",
        "title": "Claude Code feature record",
        "description": "Extract Claude Code feature record",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "claude-features", "--skip-gate"],
        "when_installed": "ucp-ctl",
        "after": ["node"],
        "before": ["docker", "services", "restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "agy-features",
        "entrypoint": "mpgateway.features:run_agy_features_phase",
        "kind": "step",
        "title": "Antigravity feature record",
        "description": "Extract Antigravity feature record",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "agy-features", "--skip-gate"],
        "when_installed": "ucp-ctl",
        "after": ["claude-features"],
        "before": ["docker", "services", "restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "agy-gate",
        "entrypoint": "mpgateway.features:run_agy_gate_phase",
        "kind": "step",
        "title": "Antigravity wire audit",
        "description": "Two-sided Antigravity wire audit",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "agy-gate", "--quiet-ok"],
        "when_installed": "ucp-ctl",
        "after": ["agy-features"],
        "before": ["docker", "services", "restart-stale"],
        "dry_run_args": [],
        "json_args": ["--json"],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "codex-features",
        "entrypoint": "mpgateway.features:run_codex_features_phase",
        "kind": "step",
        "title": "Codex feature record",
        "description": "Extract Codex feature record",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "codex-features"],
        "when_installed": "ucp-ctl",
        "after": ["agy-gate"],
        "before": ["docker", "services", "restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "model-context",
        "entrypoint": "mpgateway.features:run_model_context_phase",
        "kind": "step",
        "title": "CPA model-context record",
        "description": "Extract CPA model-context record",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "model-context"],
        "when_installed": "ucp-ctl",
        "after": ["codex-features"],
        "before": ["docker", "services", "restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "cpa-overrides-agent",
        "entrypoint": "mpgateway.cpa.phases:run_cpa_overrides_agent_phase",
        "kind": "step",
        "title": "CPA overrides LaunchAgent",
        "description": "CPA upstream overrides LaunchAgent",
        "argv": ["ucp-ctl", "--profile", "{profile}", "cpa-overrides", "install"],
        "when_installed": "ucp-ctl",
        "after": ["services", "model-context"],
        "before": ["restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "cpa-overrides",
        "entrypoint": "mpgateway.cpa.phases:run_cpa_overrides_phase",
        "kind": "step",
        "title": "CPA upstream overrides",
        "description": "CPA upstream overrides and credential policy sync",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-overrides"],
        "when_installed": "ucp-ctl",
        "after": ["cpa-overrides-agent"],
        "before": ["restart-stale"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "cpa-session",
        "entrypoint": "mpgateway.cpa.phases:run_cpa_session_phase",
        "kind": "step",
        "title": "CPA OpenCode session mapping",
        "description": "OpenCode session header mapping in CPA config",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-session"],
        "when_installed": "ucp-ctl",
        "after": ["cpa-overrides"],
        "before": ["restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "cpa-fingerprint",
        "entrypoint": "mpgateway.cpa.phases:run_cpa_fingerprint_phase",
        "kind": "step",
        "title": "CPA Claude client fingerprint",
        "description": "Synchronize CPA Claude client fingerprint",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa", "fingerprint"],
        "when_installed": "ucp-ctl",
        "after": ["cpa-session"],
        "before": ["restart-stale"],
        "dry_run_args": ["--dry-run"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
    {
        "name": "cpa-sweep-leftovers",
        "entrypoint": "mpgateway.cpa.phases:run_sweep_leftovers_phase",
        "kind": "cleanup",
        "title": "CPA request-body leftover sweep",
        "description": "Sweep CPA request-body leftover folders",
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-sweep-leftovers"],
        "when_installed": "ucp-ctl",
        "after": ["cpa-fingerprint"],
        "before": ["restart-stale"],
        "dry_run_args": ["--check"],
        "json_args": [],
        "env": dict(_CPA_ENV),
    },
)

_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "claude-features": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "claude-features"],
        "when_installed": "ucp-ctl",
        "description": "Extract Claude Code feature record",
        "env": dict(_CPA_ENV),
    },
    "agy-features": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "agy-features"],
        "when_installed": "ucp-ctl",
        "description": "Extract Antigravity feature record",
        "env": dict(_CPA_ENV),
    },
    "agy-gate": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "agy-gate"],
        "when_installed": "ucp-ctl",
        "description": "Two-sided Antigravity wire audit",
        "env": dict(_CPA_ENV),
    },
    "codex-features": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "codex-features"],
        "when_installed": "ucp-ctl",
        "description": "Extract Codex feature record",
        "env": dict(_CPA_ENV),
    },
    "model-context": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "model-context"],
        "when_installed": "ucp-ctl",
        "description": "Extract CPA model-context record",
        "env": dict(_CPA_ENV),
    },
    "cpa": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa"],
        "when_installed": "ucp-ctl",
        "description": "Synchronize CPA Claude client fingerprint",
        "env": dict(_CPA_ENV),
    },
    "cpa-session": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-session"],
        "when_installed": "ucp-ctl",
        "description": "OpenCode session header mapping in CPA config",
        "env": dict(_CPA_ENV),
    },
    "cpa-overrides": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-overrides"],
        "when_installed": "ucp-ctl",
        "description": "CPA upstream overrides and credential policy sync",
        "env": dict(_CPA_ENV),
    },
    "cpa-sweep-leftovers": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-sweep-leftovers"],
        "when_installed": "ucp-ctl",
        "description": "Sweep CPA request-body leftover folders",
        "env": dict(_CPA_ENV),
    },
    "cpa-keys": {
        "argv": ["ucp-ctl", "--profile", "{profile}", "--settings-dir", "{gateway_settings_dir}", "cpa-keys"],
        "when_installed": "ucp-ctl",
        "description": "Manage CPA provider API keys and Vertex route wiring",
        "env": dict(_CPA_ENV),
    },
}

_LAUNCH_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "label": CPA_OVERRIDES_DEFAULT_LABEL,
        "service_suffix": CPA_OVERRIDES_SERVICE_SUFFIX,
        "domain": "gui",
        "program_arguments": ["ucp-cpa-overrides", "--agent"],
        "start_interval": 1800,
        "throttle_interval": 10,
        "run_at_load": True,
    },
)


_MANIFEST_SPEC: dict[str, Any] = {
    "name": "gateway",
    "package": "mpgateway",
    "description": "UniClaudeProxy LLM routing gateway, feature extractors, wire audit, and CPA management.",
    "binary": "ucp-ctl",
    "module": "mpgateway.commands",
    "cli_commands": _CLI_COMMANDS,
    "phases": _PHASES,
    "wrapper_commands": _WRAPPER_COMMANDS,
    "requires": _REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return ``mpgateway``'s declarative standalone wrapper manifest (schema_version: 1)."""
    return build_wrapper_manifest(**_MANIFEST_SPEC, extra={"launch_agents": [dict(a) for a in _LAUNCH_AGENTS]})
