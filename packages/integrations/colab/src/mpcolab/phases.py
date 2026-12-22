"""Standalone phases for the Colab integration (``run_*_phase(profile, *, dry_run)``).

Self-contained: validates the Colab account registry, reconciles Colab's Claude settings
permission and MCP registration, manages the ``colab-keepalive`` LaunchAgent via
:func:`mpcore.launchd.reconcile_declared_service`, and returns Colab's declarative
Claude settings fragment without ever importing ``mpclaude`` or ``mpcli``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any

from mpcore.claude_settings import sync_settings_fragment
from mpcore.launchd import (
    DeclaredServiceResult,
    DeclaredServiceTarget,
    ServiceSpec,
    reconcile_declared_service,
)
from mpcore.paths import brew_prefix as _core_brew_prefix
from mpcore.plugin_manifest import resolve_managed_command, sync_claude_mcp_entry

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
    return Path(source.get("HOME") or Path.home()) / ".local" / "bin"


def resolve_mcp_command(env: Mapping[str, str] | None = None) -> str:
    """Resolve the ``colab-multi-mcp`` command path (prefers ``~/.local/bin/colab-multi-mcp`` or PATH)."""
    return resolve_managed_command(MCP_COMMAND, env=env)


def sync_claude_settings(
    *,
    settings_path: Path | None = None,
    check: bool = False,
    uninstall: bool = False,
) -> tuple[str, list[str]]:
    """Reconcile Colab's ``mcp__colab__*`` allow permission in ``~/.claude/settings.json`` under lock."""
    def _summary(target: Path, is_check: bool, is_uninstall: bool) -> str:
        verb = ("would remove" if is_check else "removed") if is_uninstall else ("would add" if is_check else "added")
        return f"{verb} {PERMISSION_RULE} in {target}"

    return sync_settings_fragment(
        claude_settings_fragment(),
        path=settings_path,
        check=check,
        uninstall=uninstall,
        change_summary=_summary,
    )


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


def default_keepalive_profile(*, plist_dir: Path | None = None) -> Any:
    """Build a fallback profile declaring the colab-keepalive LaunchAgent (anchor-wrapped when available)."""
    home = Path.home()
    local_bin = _default_bin_dir()
    brew_bin = _core_brew_prefix() / "bin"
    tool_bin = shutil.which("colab-keepalive") or str(local_bin / "colab-keepalive")
    anchor = home / "Applications" / "Workspace Host.app" / "Contents" / "MacOS" / "workspace-host"
    prog_args = [str(anchor), "--once", "--", tool_bin, "run"] if anchor.is_file() and os.access(anchor, os.X_OK) else [tool_bin, "run"]
    spec = ServiceSpec(
        label=KEEPALIVE_DEFAULT_LABEL,
        program_arguments=prog_args,
        environment_variables={
            "HOME": str(home),
            "LANG": os.environ.get("LANG") or "en_US.UTF-8",
            "PATH": f"{local_bin}:{brew_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        start_interval=240,
        run_at_load=True,
        throttle_interval=30,
        plist_dir=str(plist_dir or (home / "Library" / "LaunchAgents")),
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


def _format_service_outcome(result: DeclaredServiceResult, *, retire: bool, check: bool, profile: Any) -> tuple[str, str]:
    label = result.label
    if result.status == "disabled":
        raise LookupError(f"{label} is declared but disabled by the profile's module gates")
    if result.status == "missing":
        return "missing", f"no service ending in {KEEPALIVE_SERVICE} is declared in the machine profile"
    if result.status == "deferred" and result.deferral is not None:
        d = result.deferral
        retired = (getattr(profile, "service_retired_labels", None) or {}).get(label, ())
        hint = f"retired legacy service {retired[0]} is still active " if retired else ""
        return "failed", f"{label} deferred: {hint}(anchor pid={d.anchor_pid}, dependents={d.dependents})"
    if result.status == "failed":
        return "failed", "; ".join(result.errors) or f"{label} did not verify after loading"
    if retire:
        if result.status == "changed":
            return "changed", f"{label} {'would be removed' if check else 'removed'}"
        return "ok", f"{label} {'is not installed' if check else 'was not installed'}"
    if result.status == "changed":
        return "changed", f"{label} {'would be installed' if check else 'installed'}"
    return "ok", f"{label} is current"


def install_keepalive_service(
    profile: Any, *, check: bool = False, runner: Any = None, plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Write and load the profile-declared keepalive LaunchAgent via ``mpcore.launchd``."""
    spec = _resolve_keepalive_spec(profile)
    if spec is None:
        return "missing", f"no service ending in {KEEPALIVE_SERVICE} is declared in the machine profile"
    res = reconcile_declared_service(
        profile,
        "apply",
        DeclaredServiceTarget(label=spec.label, plist_dir=plist_dir, domain=getattr(spec, "domain", "gui")),
        dry_run=check,
        runner=runner,
    )
    return _format_service_outcome(res, retire=False, check=check, profile=profile)


def uninstall_keepalive_service(
    profile: Any, *, check: bool = False, runner: Any = None, plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Boot out and delete the keepalive LaunchAgent via ``mpcore.launchd``."""
    spec = _resolve_keepalive_spec(profile)
    label = spec.label if spec is not None else KEEPALIVE_DEFAULT_LABEL
    domain = getattr(spec, "domain", "gui") if spec is not None else "gui"
    res = reconcile_declared_service(
        profile,
        "retire",
        DeclaredServiceTarget(label=label, plist_dir=plist_dir, domain=domain, allow_undeclared_retire=True),
        dry_run=check,
        runner=runner,
    )
    return _format_service_outcome(res, retire=True, check=check, profile=profile)


def sync_mcp_entry(**kwargs: Any) -> tuple[str, list[str]]:
    """Reconcile the user-scope ``colab`` MCP entry via ``claude mcp`` (or locked JSON fallback when CLI absent)."""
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
    base = {"status": "ok", "actions": [], "warnings": []} if apply_fragment is None else apply_fragment(fragment, dry_run, False)
    return {**base, "claude_fragment": fragment, "mcp_server": {MCP_SERVER_NAME: dict(COLAB_MCP_SPEC)}}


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
