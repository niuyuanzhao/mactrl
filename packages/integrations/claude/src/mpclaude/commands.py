"""Legacy ``update <name>`` commands for the Claude integration: ``macctl_command(profile, name, argv)``."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from typing import Any

from . import claude_audit, claude_setup, mcp, yolonot_approvals
from .integration_settings import ClaudeIntegrationSettings, resolve_settings
from .manifest import wrapper_manifest
from .phases import YOLONOT_SERVICE, run_knowledge_phase
from .services import install_service, uninstall_service

SETTINGS_COMMANDS = {
    "claude-auto-mode": "auto-mode-bridge",
    "claude-subagents": "subagent-routing",
    "claude-bg-isolation": "bg-isolation",
    "claude-autoupdater": "autoupdater",
    "claude-deeplink": "deeplink",
    "claude-feedback-optout": "feedback-optout",
    "claude-artifact-optout": "artifact-optout",
    "claude-request-timeout": "request-timeout",
    "claude-gateway-hints": "gateway-hints",
    "claude-notify": "notify",
    "claude-explain-hook": "concept-explain",
    "claude-icloud-hook": "icloud",
    "claude-voice-hook": "voice",
}


def _context_flags(settings: ClaudeIntegrationSettings) -> list[str]:
    flags = ["--workspace-url", settings.workspace_url, "--gateway-url", settings.gateway_url]
    for owner, markers in settings.legacy_markers.items():
        flags += [arg for marker in markers for arg in ("--legacy-marker", f"{owner}={marker}")]
    return flags


def settings_command(owner: str, argv: Sequence[str], settings: ClaudeIntegrationSettings) -> int:
    """``[install|uninstall] [--check] [--replace] [--timeout-ms N]`` for one settings owner."""
    args = list(argv)
    action = "apply"
    if args[:1] in (["install"], ["uninstall"]):
        action = "remove" if args.pop(0) == "uninstall" else "apply"
    return claude_setup.main([action, "--only", owner, *_context_flags(settings), *args])


def _print_result(result: dict[str, Any]) -> int:
    for line in result.get("actions", []):
        print(line)
    for line in result.get("warnings", []):
        print(line, file=sys.stderr)
    if result.get("message"):
        print(result["message"], file=sys.stderr if result["status"] == "failed" else sys.stdout)
    return int(result.get("exit_code", 0))


def service_command(profile: Any, suffix: str, action: str) -> int:
    """Legacy ``install|uninstall`` of a profile-declared LaunchAgent."""
    try:
        status, message = (uninstall_service if action == "uninstall" else install_service)(profile, suffix)
    except LookupError as exc:
        status, message = "failed", str(exc)
    print(message, file=sys.stderr if status in ("failed", "missing") else sys.stdout)
    return {"failed": 1, "missing": 2}.get(status, 0)


def macctl_command(profile: Any, name: str, argv: Sequence[str]) -> int:
    """Run one Claude integration command by name with its remaining arguments; return the exit code."""
    args = list(argv)
    if name == "--wrapper-manifest" or args[:1] == ["--wrapper-manifest"]:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    settings = resolve_settings(profile)
    if name in SETTINGS_COMMANDS:
        return settings_command(SETTINGS_COMMANDS[name], args, settings)
    if name == "claude-mcp":
        return mcp.main(args)
    if name == "claude-md":
        if settings.global_claude_md is None:
            print("global_claude_md is not configured in the Claude integration settings.", file=sys.stderr)
            return 2
        legacy = [arg for block in settings.legacy_block_names for arg in ("--legacy-block-name", block)]
        rc = claude_setup.main(["claude-md", "--source", str(settings.global_claude_md), *legacy, *args])
        if settings.claude_select_tools_source is not None and "--uninstall" not in args:
            tools_args = ["tools", "--source", str(settings.claude_select_tools_source)]
            if "--check" in args:
                tools_args.append("--check")
            rc = claude_setup.main(tools_args) or rc
        return rc
    if name == "claude-knowledge":
        return _print_result(run_knowledge_phase(profile, dry_run="--check" in args))
    if name == "claude-keybindings":
        return claude_audit.main(["keybindings", *args])
    if name == "model-drift":
        if settings.gateway_routes is None:
            print("gateway_routes is not configured in the Claude integration settings.", file=sys.stderr)
            return 2
        return claude_audit.main([
            "model-drift",
            "--routes",
            str(settings.gateway_routes),
            "--catalog-url",
            settings.gateway_url + "/__catalog",
            "--verbose",
            *args,
        ])
    if name == "claude-status":
        from . import session_supervisor
        return session_supervisor.status_main()
    if name == "claude-migrate-legacy":
        return claude_setup.main(["migrate-legacy", *args])
    if name == "claude-respawn":
        from . import session_supervisor
        return session_supervisor.respawn_sessions(argv=args)
    if name == "yolonot":
        if args[:1] in ([], ["install"], ["uninstall"]):
            return service_command(profile, YOLONOT_SERVICE, args[0] if args else "install")
        root = [] if settings.yolonot_data_root is None else ["--data-root", str(settings.yolonot_data_root)]
        return yolonot_approvals.main([*root, *args])
    print(f"Unknown Claude integration command: {name}", file=sys.stderr)
    return 2
