"""Install or remove one profile-declared LaunchAgent through the machine reconciler.

Services stay declared in the machine profile (one source of truth); these helpers build
:class:`mpcore.launchd.LaunchdAdapter` directly from the profile's ``ServiceSpec`` and module
gates without importing ``mpcli``, so legacy ``install``/``uninstall`` subcommands work
independently.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mpcore.launchd import (
    LaunchdAdapter,
    adapter_for_service,
    deferred_retired_for,
    retire_legacy_services,
    service_plist_dir,
)
from mpcore.reconcile import PlanAction, Reconciler


def declared_label(profile: Any, suffix: str) -> str | None:
    """The declared service label ending with ``suffix``, if any."""
    labels = [service.label for service in getattr(profile, "services", []) or [] if service.label.endswith(suffix)]
    return labels[0] if len(labels) == 1 else None


def install_service(profile: Any, suffix: str, *, check: bool = False, runner: Any = None,
                    plist_dir: Path | None = None) -> tuple[str, str]:
    """Write and load the declared service; return (ok|changed|failed|missing, message)."""
    label = declared_label(profile, suffix)
    if label is None:
        return "missing", f"no service ending in {suffix} is declared in the machine profile"
    adapter, items = adapter_for_service(profile, label, runner=runner, plist_dir=plist_dir)
    desired = [item for item in items if item.id == label]
    retired_labels = tuple((getattr(profile, "service_retired_labels", None) or {}).get(label, ()))
    if check:
        retired = retire_legacy_services(adapter, retired_labels, dry_run=True) if retired_labels else []
        pending = Reconciler().plan(adapter, desired).has_changes or bool(retired)
        return ("changed" if pending else "ok"), f"{label} {'would be installed' if pending else 'is current'}"
    retired = retire_legacy_services(adapter, retired_labels, dry_run=False) if retired_labels else []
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
    return ("changed" if changed else "ok"), f"{label} {'installed' if changed else 'is current'}"


def uninstall_service(profile: Any, suffix: str, *, runner: Any = None, plist_dir: Path | None = None) -> tuple[str, str]:
    """Boot out and delete one LaunchAgent, keeping every other service.

    When the label is no longer declared in ``profile.services`` (or is disabled by
    module gates), locate its plist by label name in the profile's launchd directory
    and boot it out / unlink it directly through ``LaunchdAdapter``.
    """
    label = declared_label(profile, suffix)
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

    target_dir = _fallback_plist_dir(profile, plist_dir)
    if target_dir is None:
        return "missing", f"no service ending in {suffix} is declared and no launchd plist directory is available"
    candidates = _find_uninstall_labels(label, suffix, target_dir)
    if not candidates:
        return "ok", f"no installed LaunchAgent matching {label or suffix} in {target_dir}"
    removed: list[str] = []
    errors: list[str] = []
    for candidate in candidates:
        adapter = LaunchdAdapter(target_dir, runner=runner, domain="gui", managed_labels=(candidate,))
        observed = [item for item in adapter.inspect() if item.id == candidate]
        plist_exists = (target_dir / f"{candidate}.plist").is_file()
        if not observed and not plist_exists:
            continue
        try:
            adapter.apply_action(PlanAction(op="remove", id=candidate, reason="explicit uninstall"))
            removed.append(candidate)
        except Exception as exc:  # noqa: BLE001 - report per-label bootout/unlink errors
            errors.append(f"{candidate}: {exc}")
    if errors:
        return "failed", "; ".join(errors)
    if not removed:
        return "ok", f"{label or suffix} was not installed"
    return "changed", f"{', '.join(removed)} removed"


def _fallback_plist_dir(profile: Any, plist_dir: Path | None) -> Path | None:
    if plist_dir is not None:
        return Path(plist_dir).expanduser().resolve()
    for service in getattr(profile, "services", []) or []:
        if getattr(service, "domain", "gui") != "gui":
            continue
        raw = getattr(service, "plist_dir", None)
        if raw:
            return Path(raw).expanduser().resolve()
    return (Path.home() / "Library" / "LaunchAgents").resolve()


def _find_uninstall_labels(declared: str | None, suffix: str, target_dir: Path) -> list[str]:
    if declared is not None:
        return [declared]
    found: list[str] = []
    if target_dir.is_dir():
        for path in sorted(target_dir.glob("*.plist")):
            if not path.is_symlink() and path.is_file() and (path.stem == suffix or path.stem.endswith("." + suffix)):
                found.append(path.stem)
    if found:
        return found
    if "." in suffix:
        return [suffix]
    return [f"org.macos-platform.{suffix}"]
