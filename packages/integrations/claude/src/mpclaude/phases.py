"""macctl phases for the Claude integration (``run_*_phase(profile, *, dry_run)``).

Each phase reproduces one step of the Claude setup/update flow and returns a mapping with ``status``
(ok, changed, failed or skipped), ``message``, ``actions``, ``warnings`` and ``exit_code``.
``dry_run`` computes the outcome without writing anything.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mpcore.plugin_manifest import phase_result_dict

from . import claude_audit, claude_setup, knowledge_location, mcp
from .claude_profile import SetupContext, declarations, default_bin_dir, stage_kill_guard_hook
from .integration_settings import ClaudeIntegrationSettings, resolve_settings
from .paths import state_dir
from .services import install_service
from .settings import SettingsReconciler, config_dir

Result = dict[str, Any]
YOLONOT_SERVICE = "yolonot-keep-approvals"


def _result(status: str, message: str = "", *, actions: Sequence[str] = (), warnings: Sequence[str] = (), exit_code: int | None = None) -> Result:
    return phase_result_dict(None, status, message=message, actions=actions, warnings=warnings, exit_code=exit_code)


def setup_context(settings: ClaudeIntegrationSettings) -> SetupContext:
    """Install-time context from integration settings."""
    return SetupContext(
        bin_dir=default_bin_dir(),
        workspace_url=settings.workspace_url,
        gateway_url=settings.gateway_url,
        extra_markers=dict(settings.legacy_markers),
    )


def apply_owners(
    owners: Sequence[str],
    *,
    dry_run: bool,
    settings: ClaudeIntegrationSettings,
    settings_file: Path | None = None,
) -> Result:
    """Reconcile the named settings owners and map the report to a phase result."""
    path = settings_file or config_dir() / "settings.json"
    reconciler = SettingsReconciler(
        path,
        declarations(setup_context(settings), only=owners),
        rotate_dir=path.parent / "mp-settings-backups",
    )
    report = reconciler.apply(check=dry_run)
    actions = [f"{'would update' if dry_run else 'updated'} settings for {owner}" for owner in report.owners_changed]
    if report.errors:
        return _result("failed", "; ".join(f"{owner}: {error}" for owner, error in report.errors.items()),
                       actions=actions)
    return _result("changed" if report.changed else "ok", actions=actions)


def run_mcp_phase(profile: Any, *, dry_run: bool) -> Result:
    """User-scope MCP servers through the official `claude mcp` CLI."""
    registry = mcp.managed_registry()
    if dry_run:
        plan = registry.plan()
        pending = [action.id for action in plan.actions if action.op in {"add", "update"}]
        return _result("changed" if pending else "ok", actions=[f"would register {name}" for name in pending])
    report = registry.apply()
    if report.errors or not report.verified:
        return _result("failed", "; ".join(report.errors) or "MCP registration not verified")
    return _result("ok", actions=[f"registered {name}" for name in mcp.MANAGED_SERVERS])


def run_claude_md_phase(profile: Any, *, dry_run: bool) -> Result:
    """Global CLAUDE.md import block (and claude-select tools file when declared)."""
    settings = resolve_settings(profile)
    actions: list[str] = []
    changed = False
    if settings.global_claude_md is None and settings.claude_select_tools_source is None:
        return _result("skipped", "global_claude_md is not configured in the Claude integration settings")
    try:
        if settings.global_claude_md is not None:
            outcome = claude_setup.sync_import_block(
                config_dir() / "CLAUDE.md",
                settings.global_claude_md,
                legacy_names=settings.legacy_block_names,
                check=dry_run,
            )
            if outcome != "unchanged":
                changed = True
                actions.append(f"CLAUDE.md import: {outcome}")
        tools_src = settings.claude_select_tools_source
        if tools_src is None and settings.global_claude_md is not None:
            sibling = settings.global_claude_md.parent / "claude-select-tools.txt"
            if sibling.is_file():
                tools_src = sibling
        if tools_src is not None:
            dest = claude_setup.default_tools_dest()
            outcome = claude_setup.sync_tools_file(tools_src, dest, check=dry_run)
            if outcome != "unchanged":
                changed = True
                actions.append(f"claude-select tools ({dest}): {outcome}")
    except (ValueError, OSError) as exc:
        return _result("failed", str(exc), actions=actions)
    return _result("changed" if changed else "ok", actions=actions)


def run_subagents_phase(profile: Any, *, dry_run: bool) -> Result:
    """Subagent route env (CLAUDE_CODE_SUBAGENT_MODEL) and retired vendor-branded symlink cleanup."""
    settings = resolve_settings(profile)
    result = apply_owners(("subagent-routing",), dry_run=dry_run, settings=settings)
    if result["status"] == "failed":
        return result
    retired = claude_setup.remove_retired_agent_symlinks(config_dir() / "agents", check=dry_run)
    if retired:
        names = ", ".join(path.name for path in retired)
        verb = "would remove" if dry_run else "removed"
        actions = [*result["actions"], f"{verb} retired agent symlinks: {names}"]
        return _result("changed", actions=actions, warnings=result["warnings"])
    return result


def run_artifact_optout_phase(profile: Any, *, dry_run: bool) -> Result:
    """Artifact tool opt-out."""
    return apply_owners(("artifact-optout",), dry_run=dry_run, settings=resolve_settings(profile))


def run_kill_guard_phase(profile: Any, *, dry_run: bool) -> Result:
    """Kill-guard hook (staged outside uv CPython tree) and native deny rules."""
    staged_script, staged_changed = stage_kill_guard_hook(check=dry_run)
    result = apply_owners(("kill-guard",), dry_run=dry_run, settings=resolve_settings(profile))
    if staged_changed and result["status"] != "failed":
        verb = "would stage" if dry_run else "staged"
        actions = [f"{verb} kill-guard hook at {staged_script}", *result["actions"]]
        return _result("changed", result.get("message", ""), actions=actions, warnings=result["warnings"])
    return result


def run_explain_hook_phase(profile: Any, *, dry_run: bool) -> Result:
    """Concept explanation handoff PreToolUse hook and host HMAC key."""
    from . import explain_hook

    if not dry_run:
        explain_hook.ensure_key(explain_hook.key_path(for_create=True))
    return apply_owners(("concept-explain",), dry_run=dry_run, settings=resolve_settings(profile))


def run_knowledge_phase(profile: Any, *, dry_run: bool) -> Result:
    """Knowledge vault location: declared vault matches, notes root exists, iCloud Keep Downloaded."""
    settings = resolve_settings(profile)
    if settings.knowledge_vault is None:
        return _result("skipped", "knowledge_vault is not configured in the Claude integration settings")
    changes, problems = knowledge_location.sync_vault_location(
        settings.knowledge_vault, bundle_settings=settings.workspace_bundle_settings, check=dry_run)
    return knowledge_location.describe(changes, problems)


def service_phase(profile: Any, suffix: str, *, dry_run: bool) -> Result:
    """Reconcile one declared LaunchAgent and map the outcome to a phase result."""
    try:
        status, message = install_service(profile, suffix, check=dry_run)
    except LookupError as exc:
        return _result("failed", str(exc))
    if status == "missing":
        return _result("failed", message + "; add its ServiceSpec to the profile")
    return _result(status, "" if status == "ok" else message, actions=[] if status == "ok" else [message])


def run_client_phase(
    profile: Any,
    *,
    dry_run: bool,
    post_handoff: Callable[[], Result] | None = None,
) -> Result:
    """Roll managed Claude Code sessions onto the installed client; optional post-handoff hook."""
    from . import session_supervisor

    del profile
    if dry_run:
        return _result("ok", "session handoff is skipped in a dry run")
    handoff_rc = session_supervisor.respawn_sessions() if shutil.which("claude") else 0
    hook_result = post_handoff() if post_handoff is not None else _result("ok")
    if handoff_rc and shutil.which("claude"):
        handoff_rc = session_supervisor.respawn_sessions()
    if hook_result.get("exit_code") or handoff_rc:
        message = (
            f"Claude update incomplete: handoff rc={handoff_rc}"
            + (f", post-handoff rc={hook_result.get('exit_code')}" if hook_result.get("exit_code") else "")
            + "; see claude-status"
        )
        return _result(
            "failed",
            message,
            actions=hook_result.get("actions", ()),
            warnings=hook_result.get("warnings", ()),
            exit_code=int(hook_result.get("exit_code") or handoff_rc),
        )
    return _result("ok", actions=hook_result.get("actions", ()), warnings=hook_result.get("warnings", ()))


def run_model_drift_check(profile: Any, *, dry_run: bool) -> Result:
    """Read-only model/route drift report (the baseline rolls only from a non-empty catalog when not dry_run)."""
    settings = resolve_settings(profile)
    if settings.gateway_routes is None:
        return _result("skipped", "gateway_routes is not configured in the Claude integration settings")
    findings, notes = claude_audit.model_drift(
        config_dir() / "settings.json",
        settings.gateway_routes,
        state_dir() / "model-baseline.json",
        settings.gateway_url + "/__catalog",
        dry_run=dry_run,
    )
    unchecked = [note for note in notes if "not checked" in note or note.startswith("cannot")]
    return _result("ok", warnings=[*findings, *unchecked])


def run_keybindings_check(profile: Any, *, dry_run: bool) -> Result:
    """Read-only keybinding warnings from `claude --debug`."""
    del profile, dry_run
    base = config_dir()
    claude = shutil.which("claude")
    if not (base / "keybindings.json").is_file() or not claude:
        return _result("ok")
    warnings = claude_audit.keybinding_warnings(claude, base / "debug")
    if warnings is None:
        return _result("ok", warnings=["no [keybindings] result from claude --debug; not checked this time"])
    return _result("ok", warnings=warnings)
