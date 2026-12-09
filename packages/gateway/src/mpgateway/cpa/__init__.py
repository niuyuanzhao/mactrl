"""CLIProxyAPI (CPA) management owned by the gateway: overrides, auth policy, keys, fingerprint, chores."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from mpcore.launchd import (
    LaunchdAdapter,
    adapter_for_service,
    deferred_retired_for,
    retire_legacy_services,
    service_plist_dir,
)
from mpcore.paths import state_dir as _core_state_dir
from mpcore.reconcile import PlanAction, Reconciler

CPA_SETTINGS_ENV = "MPGATEWAY_CPA_SETTINGS"
LEGACY_SETTINGS_ENV = "MPCLAUDE_SETTINGS"
STATE_DIR_ENV = "MPGATEWAY_STATE_DIR"
LEGACY_STATE_DIR_ENV = "MPCLAUDE_STATE_DIR"
CPA_OVERRIDES_SERVICE = "cpa-overrides"

_PATH_FIELDS = (
    "cpa_conf",
    "cpa_auth_dir",
    "cpa_declaration",
    "cpa_status",
    "cpa_policy",
    "cpa_management_env",
    "cpa_specs_dir",
    "gateway_client_baseline",
    "docker_data_root",
    "homebrew_prefix",
)


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    """``$MPGATEWAY_STATE_DIR``, else ``$MPCLAUDE_STATE_DIR``, else ``$MACTRL_STATE_DIR``, else ``~/Library/Application Support/mactrl``."""
    return _core_state_dir(env=env, override_envs=(STATE_DIR_ENV, LEGACY_STATE_DIR_ENV))


class CpaSettings(BaseModel):
    """Machine-level paths for CPA sync, fingerprint, chores, and key-group commands."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    cpa_conf: Path | None = None
    cpa_auth_dir: Path | None = None
    cpa_declaration: Path | None = None
    cpa_status: Path | None = None
    cpa_policy: Path | None = None
    cpa_management_env: Path | None = None
    cpa_specs_dir: Path | None = None
    gateway_client_baseline: Path | None = None
    docker_data_root: Path | None = None
    homebrew_prefix: Path = Path("/opt/homebrew")


def load_cpa_settings_file(path: Path) -> CpaSettings:
    """Load and validate a YAML/JSON CPA settings file, anchoring relative paths at its directory."""
    resolved_path = path.expanduser().resolve()
    raw = yaml.safe_load(resolved_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{resolved_path} must contain a mapping.")
    data: dict[str, Any] = dict(raw)
    if "cpa_specs_dir" not in data and (resolved_path.parent / "cpa").is_dir():
        data["cpa_specs_dir"] = resolved_path.parent / "cpa"
    for field_name in _PATH_FIELDS:
        if isinstance(data.get(field_name), str):
            value = Path(data[field_name]).expanduser()
            data[field_name] = value if value.is_absolute() else (resolved_path.parent / value).resolve()
    return CpaSettings.model_validate(data)


def _cpa_settings_from_plugins(profile: Any) -> str:
    plugins = getattr(profile, "plugins", None)
    if not isinstance(plugins, (list, tuple)):
        return ""
    enabled_raw = getattr(profile, "enabled_modules", None)
    enabled_modules = (
        set(enabled_raw)
        if isinstance(enabled_raw, (list, tuple, set, frozenset)) and enabled_raw
        else None
    )
    profile_path_raw = getattr(profile, "profile_path", None)
    profile_dir = Path(str(profile_path_raw)).expanduser().parent if profile_path_raw else None
    for entry in plugins:
        if isinstance(entry, Mapping):
            enabled = entry.get("enabled", True)
            module = entry.get("module")
            variables = entry.get("vars")
        else:
            enabled = getattr(entry, "enabled", True)
            module = getattr(entry, "module", None)
            variables = getattr(entry, "vars", None)
        if enabled is False:
            continue
        if module and enabled_modules is not None and module not in enabled_modules:
            continue
        if not isinstance(variables, Mapping):
            continue
        raw = variables.get("cpa_settings")
        if isinstance(raw, str) and raw.strip():
            candidate = Path(raw.strip()).expanduser()
            if not candidate.is_absolute() and profile_dir is not None:
                candidate = (profile_dir / candidate).resolve()
            return str(candidate)
    return ""


def resolve_cpa_settings(profile: Any = None, env: Mapping[str, str] | None = None) -> CpaSettings:
    """Resolve CPA settings from env (``MPGATEWAY_CPA_SETTINGS`` / ``MPCLAUDE_SETTINGS``), profile, or defaults."""
    source = os.environ if env is None else env
    declared = (source.get(CPA_SETTINGS_ENV) or "").strip() or (source.get(LEGACY_SETTINGS_ENV) or "").strip()
    if not declared and profile is not None:
        containers = getattr(profile, "containers", None)
        gateway = getattr(containers, "gateway", None) if containers is not None else None
        if isinstance(containers, Mapping):
            gateway = containers.get("gateway")
        if isinstance(gateway, Mapping):
            declared = gateway.get("cpa_settings") or ""
        elif gateway is not None:
            declared = getattr(gateway, "cpa_settings", None) or ""
        if not declared:
            machine = getattr(profile, "machine", None)
            declared = getattr(machine, "cpa_settings", None) or getattr(machine, "claude_settings", None) or ""
        if not declared:
            declared = _cpa_settings_from_plugins(profile)
    if not declared:
        return CpaSettings()
    return load_cpa_settings_file(Path(str(declared)).expanduser())


def declared_service_label(profile: Any, suffix: str) -> str | None:
    """Return the unique declared service label ending with ``suffix``, or None."""
    labels = [service.label for service in getattr(profile, "services", []) or [] if service.label.endswith(suffix)]
    return labels[0] if len(labels) == 1 else None


def _retired_labels_for(profile: Any, label: str) -> list[str]:
    mapping = getattr(profile, "service_retired_labels", None)
    if not isinstance(mapping, Mapping):
        return []
    raw = mapping.get(label)
    if not raw or isinstance(raw, (str, bytes)):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def install_cpa_service(
    profile: Any,
    suffix: str = CPA_OVERRIDES_SERVICE,
    *,
    check: bool = False,
    runner: Any = None,
    plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Write and load a profile-declared CPA LaunchAgent via ``mpcore.launchd``."""
    label = declared_service_label(profile, suffix)
    if label is None:
        return "missing", f"no service ending in {suffix} is declared in the machine profile"
    adapter, items = adapter_for_service(profile, label, runner=runner, plist_dir=plist_dir)
    retired_labels = _retired_labels_for(profile, label)
    retired = retire_legacy_services(adapter, retired_labels, dry_run=check) if retired_labels else []
    desired = [item for item in items if item.id == label]
    if check:
        pending = Reconciler().plan(adapter, desired).has_changes
        if pending or retired:
            details: list[str] = []
            if retired:
                details.append(f"would retire {', '.join(retired)}")
            if pending:
                details.append(f"{label} would be installed")
            return "changed", "; ".join(details)
        return "ok", f"{label} is current"
    blocked_retired = deferred_retired_for(adapter, label, retired_labels) if retired_labels else []
    if blocked_retired:
        legacy_label, deferral = blocked_retired[0]
        return (
            "failed",
            f"{label} deferred: retired legacy service {legacy_label} is still active "
            f"(anchor pid={deferral.anchor_pid}, dependents={deferral.dependents})",
        )
    report = Reconciler().apply(adapter, desired)
    if label in adapter.deferred:
        deferral = adapter.deferred[label]
        return (
            "failed",
            f"{label} deferred while anchor pid={deferral.anchor_pid} has dependents={deferral.dependents}",
        )
    if report.errors or not report.verified:
        return "failed", "; ".join(report.errors) or f"{label} did not verify after loading"
    changed = bool(report.applied or retired)
    details = []
    if retired:
        details.append(f"retired {', '.join(retired)}")
    details.append(f"{label} {'installed' if report.applied else 'is current'}")
    return ("changed" if changed else "ok"), "; ".join(details)


def uninstall_cpa_service(
    profile: Any,
    suffix: str = CPA_OVERRIDES_SERVICE,
    *,
    runner: Any = None,
    plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Boot out and remove a CPA LaunchAgent via ``mpcore.launchd``."""
    label = declared_service_label(profile, suffix)
    if label is not None:
        try:
            adapter, items = adapter_for_service(profile, label, runner=runner, plist_dir=plist_dir)
        except LookupError:
            pass
        else:
            report = Reconciler().apply(adapter, [item for item in items if item.id != label], allow_prune=True)
            if report.errors:
                return "failed", "; ".join(report.errors)
            return ("changed" if report.applied else "ok"), f"{label} {'removed' if report.applied else 'was not installed'}"
    target_dir = Path(plist_dir).expanduser().resolve() if plist_dir is not None else (
        (Path(getattr(profile, "state_dir")).expanduser() / "launchd").resolve()
        if getattr(profile, "state_dir", None)
        else (Path.home() / "Library" / "LaunchAgents").resolve()
    )
    candidates = [label] if label is not None else [
        p.stem for p in sorted(target_dir.glob("*.plist"))
        if not p.is_symlink() and p.is_file() and (p.stem == suffix or p.stem.endswith("." + suffix))
    ] if target_dir.is_dir() else []
    if not candidates:
        return "ok", f"no installed LaunchAgent matching {label or suffix} in {target_dir}"
    removed: list[str] = []
    errors: list[str] = []
    for candidate in candidates:
        adapter = LaunchdAdapter(target_dir, runner=runner, domain="gui", managed_labels=(candidate,))
        try:
            adapter.apply_action(PlanAction(op="remove", id=candidate, reason="explicit uninstall"))
            removed.append(candidate)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{candidate}: {exc}")
    if errors:
        return "failed", "; ".join(errors)
    return ("changed" if removed else "ok"), (f"{', '.join(removed)} removed" if removed else f"{suffix} was not installed")


__all__ = [
    "CPA_OVERRIDES_SERVICE",
    "CPA_SETTINGS_ENV",
    "CpaSettings",
    "install_cpa_service",
    "load_cpa_settings_file",
    "resolve_cpa_settings",
    "state_dir",
    "uninstall_cpa_service",
]
