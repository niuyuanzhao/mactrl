"""Standalone phase and settings/MCP sync helpers for the Canvas integration.

Self-contained: checks Canvas's own token store and site configuration, reconciles Canvas's
owned entries in ``~/.claude/settings.json`` and ``~/.claude.json`` using ``mpcore``, and never
imports ``mpclaude`` or ``mpcli``.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mpcore.fs import ensure_local, file_lock
from mpcore.plugin_manifest import claude_settings_lock_path, write_claude_json_locked
from mpcore.process import ProcessResult, run_argv

from . import guard_hook
from .manifest import (
    MCP_COMMAND,
    MCP_SERVER_NAME,
    READ_TOOL_RULES,
    WRITE_TOOL_RULES,
    claude_settings_fragment,
)
from .store import CanvasError, default_config_dir, load_config, save_config

McpSyncFn = Callable[[Mapping[str, Any], bool, bool], tuple[str, list[str]]]
ApplyFragmentFn = Callable[[Mapping[str, Any], bool, bool], dict[str, Any]]

CANVAS_MCP_SPEC: dict[str, Any] = {"type": "stdio", "command": MCP_COMMAND, "args": [], "env": {}}


def _default_bin_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    home = Path(source.get("HOME") or Path.home())
    return home / ".local" / "bin"


def resolve_mcp_command(env: Mapping[str, str] | None = None) -> str:
    """Resolve the ``canvas-mcp`` command path (prefers ``~/.local/bin/canvas-mcp`` or PATH, fallback name)."""
    from mpcore.plugin_manifest import resolve_managed_command

    return resolve_managed_command(MCP_COMMAND, env=env)


def resolve_guard_command(env: Mapping[str, str] | None = None) -> str:
    """Resolve the ``canvas-guard-hook`` command path for Claude Code ``PreToolUse``."""
    from mpcore.plugin_manifest import resolve_managed_command

    return resolve_managed_command(guard_hook.HOOK_MARKER, env=env)


def _claude_json_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser() / ".claude.json"
    home = Path(source.get("HOME") or Path.home())
    return home / ".claude.json"


def _claude_settings_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser() / "settings.json"
    home = Path(source.get("HOME") or Path.home())
    return home / ".claude" / "settings.json"


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{path} is not a regular file.")
    raw = path.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return doc


def _write_json_object_locked(path: Path, doc: Mapping[str, Any]) -> None:
    write_claude_json_locked(path, doc, already_locked=True, backup=True)


def _is_canvas_hook_entry(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    markers = (guard_hook.HOOK_MARKER, *guard_hook.LEGACY_HOOK_MARKERS)
    for hook in item.get("hooks") or ():
        if isinstance(hook, dict):
            cmd = str(hook.get("command", ""))
            if any(marker in cmd for marker in markers):
                return True
    return False


def _merge_canvas_settings(
    doc: Mapping[str, Any],
    *,
    guard_command: str,
    uninstall: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Apply or remove Canvas's owned permissions and PreToolUse hook while preserving all foreign entries."""
    updated = copy.deepcopy(dict(doc))
    changed = False

    perms = updated.get("permissions")
    if perms is not None and not isinstance(perms, dict):
        raise ValueError("settings.permissions must be a JSON object.")
    perms_dict: dict[str, Any] = dict(perms or {})

    rule_groups: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("allow", READ_TOOL_RULES),
        ("ask", WRITE_TOOL_RULES),
        ("deny", guard_hook.DENY_PATH_RULES),
    )

    if uninstall:
        for key, rules in rule_groups:
            if key not in perms_dict:
                continue
            cur = perms_dict.get(key)
            if cur is not None and not isinstance(cur, list):
                raise ValueError(f"settings.permissions.{key} must be a list.")
            kept = [item for item in (cur or []) if item not in rules]
            if len(kept) != len(cur or []):
                changed = True
                if kept:
                    perms_dict[key] = kept
                else:
                    perms_dict.pop(key, None)
        if changed:
            if perms_dict:
                updated["permissions"] = perms_dict
            else:
                updated.pop("permissions", None)

        hooks = updated.get("hooks")
        if hooks is not None and not isinstance(hooks, dict):
            raise ValueError("settings.hooks must be a JSON object.")
        if isinstance(hooks, dict) and isinstance(hooks.get("PreToolUse"), list):
            pre = hooks["PreToolUse"]
            kept_pre = [item for item in pre if not _is_canvas_hook_entry(item)]
            if len(kept_pre) != len(pre):
                changed = True
                if kept_pre:
                    hooks["PreToolUse"] = kept_pre
                else:
                    hooks.pop("PreToolUse", None)
                if not hooks:
                    updated.pop("hooks", None)
        return updated, changed

    for key, rules in rule_groups:
        cur = perms_dict.get(key)
        if cur is not None and not isinstance(cur, list):
            raise ValueError(f"settings.permissions.{key} must be a list.")
        cur_list = list(cur or [])
        missing = [rule for rule in rules if rule not in cur_list]
        if missing:
            cur_list.extend(missing)
            perms_dict[key] = cur_list
            changed = True
    if perms_dict and updated.get("permissions") != perms_dict:
        updated["permissions"] = perms_dict

    hooks = updated.get("hooks")
    if hooks is None:
        hooks = {}
    elif not isinstance(hooks, dict):
        raise ValueError("settings.hooks must be a JSON object.")
    pre = hooks.get("PreToolUse")
    if pre is None:
        pre = []
    elif not isinstance(pre, list):
        raise ValueError("settings.hooks.PreToolUse must be a list.")
    want_entry = {
        "matcher": guard_hook.HOOK_MATCHER,
        "hooks": [{"type": "command", "command": guard_command, "timeout": 10.0}],
    }
    ours = [item for item in pre if _is_canvas_hook_entry(item)]
    matches = (
        len(ours) == 1
        and ours[0].get("matcher") == guard_hook.HOOK_MATCHER
        and any(
            isinstance(h, dict) and h.get("command") == guard_command
            for h in (ours[0].get("hooks") or ())
        )
    )
    if not matches:
        hooks["PreToolUse"] = [item for item in pre if not _is_canvas_hook_entry(item)] + [want_entry]
        updated["hooks"] = hooks
        changed = True
    return updated, changed


def sync_claude_settings(
    *,
    settings_path: Path | None = None,
    guard_command: str | None = None,
    check: bool = False,
    uninstall: bool = False,
) -> tuple[str, list[str]]:
    """Reconcile Canvas's owned entries in ``~/.claude/settings.json`` atomically under a file lock."""
    target = settings_path or _claude_settings_path()
    cmd = guard_command or resolve_guard_command()
    try:
        if check:
            doc = _read_json_object(target)
            _, changed = _merge_canvas_settings(doc, guard_command=cmd, uninstall=uninstall)
            if not changed:
                return "ok", []
            verb = "would remove" if uninstall else "would update"
            return "changed", [f"{verb} Canvas permissions and guard hook in {target}"]
        with file_lock(claude_settings_lock_path(target)):
            doc = _read_json_object(target)
            merged, changed = _merge_canvas_settings(doc, guard_command=cmd, uninstall=uninstall)
            if not changed:
                return "ok", []
            _write_json_object_locked(target, merged)
            verb = "removed" if uninstall else "updated"
            return "changed", [f"{verb} Canvas permissions and guard hook in {target}"]
    except (OSError, ValueError) as exc:
        return "failed", [f"cannot update {target}: {exc}"]


def sync_mcp_entry(**kwargs: Any) -> tuple[str, list[str]]:
    """Reconcile the user-scope ``canvas`` MCP entry via ``claude mcp`` (or locked JSON fallback when CLI absent)."""
    from mpcore.plugin_manifest import sync_claude_mcp_entry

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
        ensure_local(path)
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return "failed", [], [f"cannot read site config {path}: {exc}"]
    if not isinstance(parsed, dict) or not isinstance(parsed.get("base_url"), str) or not parsed["base_url"].strip():
        return "failed", [], [f"site config {path} must be a JSON object with base_url"]
    allowed_hosts = parsed.get("allowed_hosts") or []
    if not isinstance(allowed_hosts, list) or any(not isinstance(h, str) for h in allowed_hosts):
        return "failed", [], [f"site config {path} allowed_hosts must be a list of strings"]
    target_dir = config_dir or default_config_dir()
    try:
        existing = load_config(target_dir)
    except CanvasError as exc:
        return "failed", [], [str(exc)]
    merged_hosts = list(dict.fromkeys([*allowed_hosts, *(existing.get("allowed_hosts") or [])]))
    want_base = parsed["base_url"].strip().rstrip("/")
    if existing.get("base_url") == want_base and set(allowed_hosts).issubset(set(existing.get("allowed_hosts") or [])):
        return "ok", [], []
    if check:
        return "changed", [f"would sync Canvas site config ({want_base})"], []
    try:
        save_config({**existing, "base_url": want_base, "allowed_hosts": merged_hosts}, config_dir=target_dir)
    except CanvasError as exc:
        return "failed", [], [str(exc)]
    return "changed", [f"synced Canvas site config ({want_base})"], []


def run_phase(
    profile: Any,
    *,
    dry_run: bool,
    mcp_sync: McpSyncFn | None = None,
    apply_fragment: ApplyFragmentFn | None = None,
) -> dict[str, Any]:
    """Validate Canvas store config, sync MCP if requested/wired, and return the declarative fragment.

    Never imports ``mpclaude``. Callers that manage Claude Code settings pass ``apply_fragment``
    (or consume ``result['claude_fragment']`` directly).
    """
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
