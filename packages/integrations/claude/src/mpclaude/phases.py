"""macctl phases for the Claude integration (``run_*_phase(profile, *, dry_run)``).

Each phase reproduces one step of the Claude setup/update flow and returns a mapping with ``status``
(ok, changed, failed or skipped), ``message``, ``actions``, ``warnings`` and ``exit_code``.
``dry_run`` computes the outcome without writing anything.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mpcore.plugin_manifest import phase_result_dict

from . import claude_audit, claude_setup, knowledge_location, mcp, memory_review, memory_store, memory_sync
from .claude_profile import SetupContext, declarations, default_bin_dir, stage_kill_guard_hook
from .integration_settings import ClaudeIntegrationSettings, resolve_settings
from .memory_hooks import SKILLS_DIR
from .memory_skills import SkillLibrary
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
        memory_dir=settings.memory_dir,
        settings_env=dict(settings.settings_env),
        egress_ca_cert=settings.egress_ca_cert,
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
    from mpcore.claude_settings import reconcile_mcp_registry

    outcome = reconcile_mcp_registry(
        mcp.MANAGED_SERVERS, managed_names=tuple(mcp.MANAGED_SERVERS), dry_run=dry_run,
    )
    if outcome["status"] == "failed":
        return _result("failed", "; ".join(outcome["errors"]) or "MCP registration not verified")
    if dry_run:
        return _result(outcome["status"], actions=outcome["actions"])
    return _result("ok", actions=[f"registered {name}" for name in mcp.MANAGED_SERVERS])


def run_claude_md_phase(profile: Any, *, dry_run: bool) -> Result:
    """Global CLAUDE.md import block (and claude-select tools file when declared)."""
    settings = resolve_settings(profile)
    if settings.global_claude_md is None and settings.claude_select_tools_source is None:
        return _result("skipped", "global_claude_md is not configured in the Claude integration settings")
    actions: list[str] = []
    try:
        md_outcome, tools_outcome, _src, dest = claude_setup.sync_claude_files(
            source=settings.global_claude_md,
            legacy_names=settings.legacy_block_names,
            tools_source=settings.claude_select_tools_source,
            check=dry_run,
        )
    except (ValueError, OSError) as exc:
        return _result("failed", str(exc), actions=actions)
    if md_outcome and md_outcome != "unchanged":
        actions.append(f"CLAUDE.md import: {md_outcome}")
    if tools_outcome and tools_outcome != "unchanged" and dest is not None:
        actions.append(f"claude-select tools ({dest}): {tools_outcome}")
    return _result("changed" if actions else "ok", actions=actions)


def run_subagents_phase(profile: Any, *, dry_run: bool) -> Result:
    """Subagent route env (CLAUDE_CODE_SUBAGENT_MODEL) and retired vendor-branded symlink cleanup."""
    settings = resolve_settings(profile)
    result = apply_owners(("subagent-routing",), dry_run=dry_run, settings=settings)
    if result["status"] == "failed":
        return result
    cleanups = claude_setup.run_owner_cleanups(
        ("subagent-routing",), home=Path.home(), agents_dir=config_dir() / "agents", check=dry_run,
    )
    if cleanups:
        return _result("changed", actions=[*result["actions"], *cleanups], warnings=result["warnings"])
    return result


def run_artifact_optout_phase(profile: Any, *, dry_run: bool) -> Result:
    """Artifact tool opt-out."""
    return apply_owners(("artifact-optout",), dry_run=dry_run, settings=resolve_settings(profile))


def run_env_phase(profile: Any, *, dry_run: bool) -> Result:
    """Declared non-secret environment entries from the Claude integration settings file."""
    settings = resolve_settings(profile)
    if not settings.settings_env:
        return _result("skipped", "settings_env is not configured in the Claude integration settings")
    return apply_owners(("integration-env",), dry_run=dry_run, settings=settings)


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


def run_memory_phase(profile: Any, *, dry_run: bool, remove: bool = False) -> Result:
    """Personal memory: the local store, its synchronized folder, the hooks and the MCP server.

    Without ``memory_dir`` in the settings, or with ``remove``, hooks and server go and everything stored stays.
    ``memory_auto_review`` applies to the local scheduler, not to the synchronized store or interactive tools.
    """
    settings = resolve_settings(profile)
    folder = None if remove else settings.memory_dir
    actions: list[str] = []
    if folder is not None:
        state = memory_store.state_folder()
        actions, problem = _prepare_memory(state, folder, dry_run=dry_run)
        if problem:
            return _result("failed", problem, actions=actions)
        try:
            review_changed = memory_review.configure_auto_review(state, settings.memory_auto_review, dry_run=dry_run)
        except (OSError, ValueError) as exc:
            return _result("failed", str(exc), actions=actions)
        if review_changed:
            mode = "enable" if settings.memory_auto_review else "pause"
            state_label = "enabled" if settings.memory_auto_review else "paused"
            actions.append(f"would {mode} automatic memory reviews" if dry_run else f"automatic memory reviews: {state_label}")
    path = config_dir() / "settings.json"
    reconciler = SettingsReconciler(path, declarations(setup_context(settings), only=("memory",)), rotate_dir=path.parent / "mp-settings-backups")
    report = reconciler.remove(check=dry_run) if folder is None else reconciler.apply(check=dry_run)
    if report.errors:
        return _result("failed", "; ".join(report.errors.values()), actions=actions)
    changed, problem = mcp.sync_optional("memory", wanted=folder is not None, check=dry_run)
    verb = ("would remove" if dry_run else "removed") if folder is None else ("would install" if dry_run else "installed")
    actions += [f"{verb} the memory {part}" for part, done in (("hooks", report.changed), ("MCP server", changed)) if done]
    if problem:
        return _result("failed", problem, actions=actions)
    if folder is None and not actions:
        return _result("skipped", "" if remove else "memory_dir is not configured in the Claude integration settings")
    return _result("changed" if actions else "ok", actions=actions)


def _prepare_memory(state: Path, folder: Path, *, dry_run: bool) -> tuple[list[str], str]:
    """Create the store, or restore it from the synchronized copy; return what was done and what went wrong."""
    fresh = not (state / memory_store.DB_NAME).is_file()
    if dry_run:
        return [f"would create the memory store in {state}"] if fresh else [], ""
    actions = [f"created the memory store in {state}"] if fresh else []
    try:
        (folder / SKILLS_DIR).mkdir(parents=True, exist_ok=True)
        if memory_sync.restore(state, folder):
            actions = [f"restored the memory store from {folder}"]
    except (OSError, ValueError) as exc:
        return [], (f"The memory copy in {folder} exists but cannot be used now ({exc}). "
                    "Nothing was created or changed; run setup again once it is readable.")
    machine = state / memory_store.MACHINE_FILE
    with memory_store.MemoryStore(state, create=True) as store:
        if not machine.is_file():  # kept from now on: the name a network gives this computer can change
            machine.write_text(memory_store.computer_name() + "\n", encoding="utf-8")
        if store.meta("folder") != str(folder):
            store.set_meta(folder=str(folder))
        SkillLibrary(folder / SKILLS_DIR).sync(store)
        try:
            if store.last_change():
                memory_sync.back_up(store, folder, force=not (folder / memory_store.DB_NAME).is_file())
            memory_sync.export(store, folder)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            return actions, f"{exc}. Hooks were left as they are."
    if knowledge_location.get_pin(folder) != knowledge_location.PIN_VALUE:
        knowledge_location.set_pin(folder)
        actions.append(f"kept {folder} downloaded")
    return actions, ""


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
