"""Standalone phase and settings/MCP sync helpers for the Canvas integration.

Self-contained: checks Canvas's own token store and site configuration, reconciles Canvas's
owned entries in ``~/.claude/settings.json`` and ``~/.claude.json`` using ``mpcore``, and never
imports ``mpclaude`` or ``mpcli``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from mpcore.claude_settings import sync_settings_fragment
from mpcore.fs import ensure_local
from mpcore.plugin_manifest import resolve_managed_command, sync_claude_mcp_entry

from . import guard_hook
from .manifest import MCP_COMMAND, MCP_SERVER_NAME, claude_settings_fragment
from .store import CanvasError, default_config_dir, load_config, save_config

McpSyncFn = Callable[[Mapping[str, Any], bool, bool], tuple[str, list[str]]]
ApplyFragmentFn = Callable[[Mapping[str, Any], bool, bool], dict[str, Any]]

CANVAS_MCP_SPEC: dict[str, Any] = {"type": "stdio", "command": MCP_COMMAND, "args": [], "env": {}}


class SiteDeclaration(BaseModel):
    """Non-secret Canvas site declaration accepted by ``set-token --site`` and ``sync --site-config``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str
    allowed_hosts: list[str] = []


class _PermissiveSiteDeclaration(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    base_url: str
    allowed_hosts: list[str] = []


def load_site_declaration(
    path: Path | str,
    *,
    strict: bool = True,
    materialize: bool = False,
) -> SiteDeclaration:
    """Parse and validate a Canvas ``site.json`` declaration."""
    target = Path(str(path)).expanduser()
    if materialize:
        ensure_local(target)
    raw = target.read_text(encoding="utf-8")
    model = SiteDeclaration if strict else _PermissiveSiteDeclaration
    parsed = model.model_validate_json(raw)
    if not parsed.base_url.strip():
        raise ValueError("base_url must be a non-empty string")
    return SiteDeclaration(base_url=parsed.base_url.strip().rstrip("/"), allowed_hosts=list(parsed.allowed_hosts))


def resolve_guard_command(env: Mapping[str, str] | None = None) -> str:
    """Resolve the ``canvas-guard-hook`` command path for Claude Code ``PreToolUse``."""
    return resolve_managed_command(guard_hook.HOOK_MARKER, env=env)


def sync_claude_settings(
    *,
    settings_path: Path | None = None,
    guard_command: str | None = None,
    check: bool = False,
    uninstall: bool = False,
) -> tuple[str, list[str]]:
    """Reconcile Canvas's owned entries in ``~/.claude/settings.json`` atomically under a file lock."""
    cmd = guard_command or resolve_guard_command()

    def _summary(target: Path, is_check: bool, is_uninstall: bool) -> str:
        verb = ("would remove" if is_check else "removed") if is_uninstall else (
            "would update" if is_check else "updated"
        )
        return f"{verb} Canvas permissions and guard hook in {target}"

    return sync_settings_fragment(
        claude_settings_fragment(command_bin=cmd),
        path=settings_path,
        check=check,
        uninstall=uninstall,
        change_summary=_summary,
    )


def sync_mcp_entry(**kwargs: Any) -> tuple[str, list[str]]:
    """Reconcile the user-scope ``canvas`` MCP entry via ``claude mcp`` (or locked JSON fallback when CLI absent)."""
    return sync_claude_mcp_entry(server_name=MCP_SERVER_NAME, mcp_spec=CANVAS_MCP_SPEC, **kwargs)


def apply_site_config(
    site_config: Path | str | None,
    *,
    config_dir: Path | None = None,
    check: bool = False,
) -> tuple[str, list[str], list[str]]:
    """Seed or reconcile non-secret ``config.json`` from a ``site.json`` declaration."""
    if not site_config:
        return "ok", [], []
    raw = str(site_config).strip()
    if not raw or ("{" in raw and "}" in raw):
        return "ok", [], []
    path = Path(raw).expanduser()
    if not path.is_file():
        return "ok", [], [f"Canvas site config not found: {path}"]
    try:
        site = load_site_declaration(path, strict=False, materialize=True)
    except (OSError, ValueError, ValidationError) as exc:
        return "failed", [], [f"cannot read site config {path}: {exc}"]
    target_dir = config_dir or default_config_dir()
    try:
        existing = load_config(target_dir)
    except CanvasError as exc:
        return "failed", [], [str(exc)]
    merged_hosts = list(dict.fromkeys([*site.allowed_hosts, *(existing.get("allowed_hosts") or [])]))
    if existing.get("base_url") == site.base_url and set(site.allowed_hosts).issubset(
        set(existing.get("allowed_hosts") or [])
    ):
        return "ok", [], []
    if check:
        return "changed", [f"would sync Canvas site config ({site.base_url})"], []
    try:
        save_config({**existing, "base_url": site.base_url, "allowed_hosts": merged_hosts}, config_dir=target_dir)
    except CanvasError as exc:
        return "failed", [], [str(exc)]
    return "changed", [f"synced Canvas site config ({site.base_url})"], []


def run_phase(
    profile: Any,
    *,
    dry_run: bool,
    mcp_sync: McpSyncFn | None = None,
    apply_fragment: ApplyFragmentFn | None = None,
) -> dict[str, Any]:
    """Validate Canvas store config, sync MCP if requested/wired, and return the declarative fragment."""
    _ = profile
    config_dir = default_config_dir()
    warnings: list[str] = []
    actions: list[str] = []
    changed = False

    try:
        load_config(config_dir)
    except CanvasError as exc:
        return {"status": "failed", "message": str(exc), "actions": actions, "warnings": warnings}

    fragment = claude_settings_fragment()
    if mcp_sync is not None:
        mcp_status, mcp_messages = mcp_sync(CANVAS_MCP_SPEC, dry_run, False)
        if mcp_status == "failed":
            return {"status": "failed", "message": "; ".join(mcp_messages), "actions": actions, "warnings": warnings}
        changed = changed or mcp_status == "changed"
        actions.extend(mcp_messages)

    if apply_fragment is not None:
        frag_result = apply_fragment(fragment, dry_run, False)
        if frag_result.get("status") == "failed":
            return frag_result
        changed = changed or frag_result.get("status") == "changed"
        actions.extend(frag_result.get("actions", ()))
        warnings.extend(frag_result.get("warnings", ()))

    if not (config_dir / "token").exists():
        warnings.append("Canvas API token is not stored yet; run `canvas-api set-token` in your own terminal.")

    return {
        "status": "changed" if changed else "ok",
        "actions": actions,
        "warnings": warnings,
        "claude_fragment": fragment,
        "mcp_server": {MCP_SERVER_NAME: dict(CANVAS_MCP_SPEC)},
    }
