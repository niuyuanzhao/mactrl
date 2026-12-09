"""Standalone phases for the Colab integration (``run_*_phase(profile, *, dry_run)``).

Self-contained: validates the Colab account registry, reconciles Colab's Claude settings
permission and MCP registration, manages the ``colab-keepalive`` LaunchAgent directly via
:class:`mpcore.launchd.LaunchdAdapter` and :class:`mpcore.reconcile.Reconciler`, and returns
Colab's declarative Claude settings fragment without ever importing ``mpclaude`` or ``mpcli``.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import stat
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from mpcore.fs import file_lock
from mpcore.launchd import (
    DEFAULT_DAEMON_DIR,
    LaunchdAdapter,
    ServiceSpec,
    default_dependents_probe,
    deferred_retired_for,
    retire_legacy_services,
)
from mpcore.paths import brew_prefix as _core_brew_prefix
from mpcore.plugin_manifest import (
    claude_settings_lock_path,
    load_service_profile_yaml,
    write_claude_json_locked,
)
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem

from .manifest import (
    KEEPALIVE_DEFAULT_LABEL,
    KEEPALIVE_SERVICE_SUFFIX,
    MCP_COMMAND,
    MCP_SERVER_NAME,
    PERMISSION_RULE,
    claude_settings_fragment,
)
from .slots import AccountError, default_registry_path, load_registry

KEEPALIVE_SERVICE = KEEPALIVE_SERVICE_SUFFIX
COLAB_MCP_SPEC: dict[str, Any] = {"type": "stdio", "command": MCP_COMMAND, "args": [], "env": {}}

McpSyncFn = Callable[[Mapping[str, Any], bool, bool], tuple[str, list[str]]]
ApplyFragmentFn = Callable[[Mapping[str, Any], bool, bool], dict[str, Any]]


def _default_bin_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    home = Path(source.get("HOME") or Path.home())
    return home / ".local" / "bin"


def resolve_mcp_command(env: Mapping[str, str] | None = None) -> str:
    """Resolve the ``colab-cli-mcp`` command path (prefers ``~/.local/bin/colab-cli-mcp`` or PATH)."""
    from mpcore.plugin_manifest import resolve_managed_command

    return resolve_managed_command(MCP_COMMAND, env=env)


def _claude_json_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    cfg_dir = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if cfg_dir:
        return Path(cfg_dir).expanduser() / ".claude.json"
    return Path(source.get("HOME") or Path.home()) / ".claude.json"


def _claude_settings_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    cfg_dir = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    if cfg_dir:
        return Path(cfg_dir).expanduser() / "settings.json"
    return Path(source.get("HOME") or Path.home()) / ".claude" / "settings.json"


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{path} is not a regular file.")
    doc = json.loads(path.read_bytes().decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return doc


def _write_json_object_locked(path: Path, doc: Mapping[str, Any]) -> None:
    write_claude_json_locked(path, doc, already_locked=True, backup=True)


def _merge_colab_permissions(doc: Mapping[str, Any], *, uninstall: bool = False) -> tuple[dict[str, Any], bool]:
    updated = copy.deepcopy(dict(doc))
    perms = updated.get("permissions")
    if perms is not None and not isinstance(perms, dict):
        raise ValueError("settings.permissions must be a JSON object.")
    perms_dict: dict[str, Any] = dict(perms or {})
    allow = perms_dict.get("allow")
    if allow is not None and not isinstance(allow, list):
        raise ValueError("settings.permissions.allow must be a list.")
    cur = list(allow or [])

    if uninstall:
        if PERMISSION_RULE not in cur:
            return updated, False
        kept = [item for item in cur if item != PERMISSION_RULE]
        if kept:
            perms_dict["allow"] = kept
        else:
            perms_dict.pop("allow", None)
        if perms_dict:
            updated["permissions"] = perms_dict
        else:
            updated.pop("permissions", None)
        return updated, True

    if PERMISSION_RULE in cur:
        return updated, False
    perms_dict["allow"] = [*cur, PERMISSION_RULE]
    updated["permissions"] = perms_dict
    return updated, True


def sync_claude_settings(
    *,
    settings_path: Path | None = None,
    check: bool = False,
    uninstall: bool = False,
) -> tuple[str, list[str]]:
    """Reconcile Colab's ``mcp__colab__*`` allow permission in ``~/.claude/settings.json`` under lock."""
    target = settings_path or _claude_settings_path()
    try:
        if check:
            doc = _read_json_object(target)
            _, changed = _merge_colab_permissions(doc, uninstall=uninstall)
            if not changed:
                return "ok", []
            verb = "would remove" if uninstall else "would add"
            return "changed", [f"{verb} {PERMISSION_RULE} in {target}"]
        with file_lock(claude_settings_lock_path(target)):
            doc = _read_json_object(target)
            merged, changed = _merge_colab_permissions(doc, uninstall=uninstall)
            if not changed:
                return "ok", []
            _write_json_object_locked(target, merged)
            verb = "removed" if uninstall else "added"
            return "changed", [f"{verb} {PERMISSION_RULE} in {target}"]
    except (OSError, ValueError) as exc:
        return "failed", [f"cannot update {target}: {exc}"]


def check_registry(registry_path: Path | None = None) -> tuple[str, str]:
    """Validate the Colab account registry when present; return ('ok'|'absent'|'invalid', message)."""
    path = registry_path or default_registry_path()
    if not path.exists() and not path.is_symlink():
        return "absent", f"no Colab account registry at {path}"
    try:
        registry = load_registry(path)
        if not registry.accounts:
            return "invalid", "Colab account registry has no accounts"
    except AccountError as exc:
        return "invalid", f"Colab account registry invalid: {exc}"
    return "ok", ""


def load_profile_from_yaml(profile_path: Path | str | None = None) -> Any | None:
    """Load and template-expand service declarations from a profile YAML (or ``$MACTRL_PROFILE`` / ``$MACCTL_PROFILE``)."""
    return load_service_profile_yaml(profile_path)


def default_keepalive_profile(*, plist_dir: Path | None = None) -> Any:
    """Build a fallback profile declaring the colab-keepalive LaunchAgent (anchor-wrapped when available)."""
    home = Path.home()
    local_bin = _default_bin_dir()
    brew_bin = _core_brew_prefix() / "bin"
    tool_bin = shutil.which("colab-keepalive") or str(local_bin / "colab-keepalive")
    anchor = home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host"
    if anchor.is_file() and os.access(anchor, os.X_OK):
        prog_args = [str(anchor), "--once", "--", tool_bin, "run"]
    else:
        prog_args = [tool_bin, "run"]
    target_dir = plist_dir or (home / "Library" / "LaunchAgents")
    env_vars = {
        "HOME": str(home),
        "LANG": os.environ.get("LANG") or "en_US.UTF-8",
        "PATH": f"{local_bin}:{brew_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    spec = ServiceSpec(
        label=KEEPALIVE_DEFAULT_LABEL,
        program_arguments=prog_args,
        environment_variables=env_vars,
        start_interval=240,
        run_at_load=True,
        throttle_interval=30,
        plist_dir=str(target_dir),
    )
    return SimpleNamespace(
        state_dir=None,
        services=[spec],
        enabled_modules=[],
        service_modules={},
        service_retired_labels={KEEPALIVE_DEFAULT_LABEL: ["com.local.colab-keepalive"]},
    )


def _resolve_keepalive_spec(profile: Any) -> Any | None:
    specs = [spec for spec in getattr(profile, "services", []) or []
             if getattr(spec, "label", "").endswith(KEEPALIVE_SERVICE)]
    return specs[0] if len(specs) == 1 else None


def _keepalive_target_dir(profile: Any, spec: Any | None, plist_dir: Path | None) -> Path:
    explicit = plist_dir or (getattr(spec, "plist_dir", None) if spec is not None else None)
    if explicit:
        return Path(explicit).expanduser().resolve()
    if spec is not None and getattr(spec, "domain", "gui") == "system":
        return Path(DEFAULT_DAEMON_DIR).resolve()
    state = getattr(profile, "state_dir", None)
    base = (Path(state).expanduser() / "launchd") if state else (Path.home() / "Library" / "LaunchAgents")
    return base.resolve()


def _keepalive_adapter(profile: Any, spec: Any, *, runner: Any = None, plist_dir: Path | None = None) -> tuple[LaunchdAdapter, list[ResourceItem]]:
    enabled = {None, *(getattr(profile, "enabled_modules", ()) or ())}
    gate = (getattr(profile, "service_modules", None) or {}).get(spec.label)
    if gate not in enabled:
        raise LookupError(f"{spec.label} is declared but disabled by the profile's module gates")
    target = _keepalive_target_dir(profile, spec, plist_dir)
    domain = getattr(spec, "domain", "gui")
    normalized = spec.model_copy(update={"plist_dir": str(target)})
    item = ResourceItem(id=spec.label, desired_state=normalized)
    host = getattr(profile, "host", None)
    anchor = getattr(host, "anchor", None) if host is not None else None
    anchor_exe = getattr(anchor, "executable", None) if anchor is not None else None
    anchors = [str(anchor_exe)] if anchor_exe else ()
    probe = default_dependents_probe(runner if runner is not None else run_argv) if anchors else None
    adapter = LaunchdAdapter(
        target,
        runner=runner,
        domain=domain,
        managed_labels=(spec.label,),
        anchor_executables=anchors,
        dependents_probe=probe,
    )
    return adapter, [item]


def install_keepalive_service(
    profile: Any, *, check: bool = False, runner: Any = None, plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Write and load the profile-declared keepalive LaunchAgent via ``mpcore.launchd``."""
    spec = _resolve_keepalive_spec(profile)
    if spec is None:
        return "missing", f"no service ending in {KEEPALIVE_SERVICE} is declared in the machine profile"
    adapter, desired = _keepalive_adapter(profile, spec, runner=runner, plist_dir=plist_dir)
    retired_labels = tuple((getattr(profile, "service_retired_labels", None) or {}).get(spec.label, ()))
    if check:
        retired = retire_legacy_services(adapter, retired_labels, dry_run=True) if retired_labels else []
        pending = Reconciler().plan(adapter, desired).has_changes or bool(retired)
        return ("changed" if pending else "ok"), f"{spec.label} {'would be installed' if pending else 'is current'}"
    retired = retire_legacy_services(adapter, retired_labels, dry_run=False) if retired_labels else []
    blocked_retired = deferred_retired_for(adapter, spec.label, retired_labels) if retired_labels else []
    if blocked_retired:
        legacy_label, deferral = blocked_retired[0]
        return (
            "failed",
            f"{spec.label} deferred: retired legacy service {legacy_label} is still active "
            f"(anchor pid={deferral.anchor_pid}, dependents={deferral.dependents})",
        )
    report = Reconciler().apply(adapter, desired)
    if spec.label in adapter.deferred:
        deferral = adapter.deferred[spec.label]
        return (
            "failed",
            f"{spec.label} deferred while anchor pid={deferral.anchor_pid} has dependents={deferral.dependents}",
        )
    if report.errors or not report.verified:
        return "failed", "; ".join(report.errors) or f"{spec.label} did not verify after loading"
    changed = bool(report.applied or retired)
    return ("changed" if changed else "ok"), f"{spec.label} {'installed' if changed else 'is current'}"


def uninstall_keepalive_service(
    profile: Any, *, runner: Any = None, plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Boot out and delete the keepalive LaunchAgent via ``mpcore.launchd``."""
    spec = _resolve_keepalive_spec(profile)
    label = spec.label if spec is not None else KEEPALIVE_DEFAULT_LABEL
    target = _keepalive_target_dir(profile, spec, plist_dir)
    domain = getattr(spec, "domain", "gui") if spec is not None else "gui"
    adapter = LaunchdAdapter(target, runner=runner, domain=domain, managed_labels=(label,))
    observed = [item for item in adapter.inspect() if item.id == label]
    plist_exists = (target / f"{label}.plist").is_file()
    if not observed and not plist_exists:
        return "ok", f"{label} was not installed"
    try:
        adapter.apply_action(PlanAction(op="remove", id=label, reason="explicit uninstall"))
    except Exception as exc:  # noqa: BLE001 - report bootout/unlink errors cleanly
        return "failed", f"{label}: {exc}"
    return "changed", f"{label} removed"


def sync_mcp_entry(**kwargs: Any) -> tuple[str, list[str]]:
    """Reconcile the user-scope ``colab`` MCP entry via ``claude mcp`` (or locked JSON fallback when CLI absent)."""
    from mpcore.plugin_manifest import sync_claude_mcp_entry

    return sync_claude_mcp_entry(server_name=MCP_SERVER_NAME, mcp_spec=COLAB_MCP_SPEC, **kwargs)


def run_sync_phase(
    profile: Any,
    *,
    dry_run: bool,
    apply_fragment: ApplyFragmentFn | None = None,
) -> dict[str, Any]:
    """Validate the account registry when present and return/apply Colab's declarative Claude fragment."""
    _ = profile
    reg_status, reg_message = check_registry()
    if reg_status == "invalid":
        return {"status": "failed", "message": reg_message, "actions": [], "warnings": []}
    fragment = claude_settings_fragment()
    if apply_fragment is not None:
        res = apply_fragment(fragment, dry_run, False)
        return {**res, "claude_fragment": fragment, "mcp_server": {MCP_SERVER_NAME: dict(COLAB_MCP_SPEC)}}
    return {
        "status": "ok",
        "actions": [],
        "warnings": [],
        "claude_fragment": fragment,
        "mcp_server": {MCP_SERVER_NAME: dict(COLAB_MCP_SPEC)},
    }


def run_keepalive_phase(
    profile: Any, *, dry_run: bool, runner: Any = None, plist_dir: Path | None = None,
) -> dict[str, Any]:
    """Install the declared keepalive LaunchAgent when an account registry exists."""
    registry = default_registry_path()
    if not registry.exists():
        return {"status": "skipped", "message": f"no Colab account registry ({registry}); keepalive is not needed",
                "actions": [], "warnings": []}
    try:
        status, message = install_keepalive_service(profile, check=dry_run, runner=runner, plist_dir=plist_dir)
    except LookupError as exc:
        return {"status": "failed", "message": str(exc), "actions": [], "warnings": []}
    if status == "missing":
        return {"status": "failed", "message": message + "; add its ServiceSpec to the profile",
                "actions": [], "warnings": []}
    return {"status": status, "message": "" if status == "ok" else message,
            "actions": [] if status == "ok" else [message], "warnings": []}
