"""Install or remove one profile-declared LaunchAgent through ``mpcore.launchd.reconcile_declared_service``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mpcore.launchd import (
    DeclaredServiceResult,
    DeclaredServiceTarget,
    reconcile_declared_service,
)


def declared_label(profile: Any, suffix: str) -> str | None:
    """The declared service label ending with ``suffix``, if any."""
    labels = [service.label for service in getattr(profile, "services", []) or [] if service.label.endswith(suffix)]
    return labels[0] if len(labels) == 1 else None


def _format_outcome(result: DeclaredServiceResult, *, suffix: str, retire: bool, check: bool, profile: Any) -> tuple[str, str]:
    label = result.label
    if result.status == "disabled":
        raise LookupError(f"{label} is declared but disabled by the profile's module gates")
    if result.status == "missing":
        return "missing", f"no service ending in {suffix} is declared in the machine profile"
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


def install_service(
    profile: Any,
    suffix: str,
    *,
    check: bool = False,
    runner: Any = None,
    plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Write and load the declared service; return (ok|changed|failed|missing, message)."""
    label = declared_label(profile, suffix)
    if label is None:
        return "missing", f"no service ending in {suffix} is declared in the machine profile"
    res = reconcile_declared_service(
        profile,
        "apply",
        DeclaredServiceTarget(label=label, plist_dir=plist_dir),
        dry_run=check,
        runner=runner,
    )
    return _format_outcome(res, suffix=suffix, retire=False, check=check, profile=profile)


def uninstall_service(
    profile: Any,
    suffix: str,
    *,
    check: bool = False,
    runner: Any = None,
    plist_dir: Path | None = None,
) -> tuple[str, str]:
    """Boot out and delete one LaunchAgent, keeping every other service."""
    label = declared_label(profile, suffix)
    target_dir = _fallback_plist_dir(profile, plist_dir)
    candidates = _find_uninstall_labels(label, suffix, target_dir)
    removed: list[str] = []
    errors: list[str] = []
    for candidate in candidates:
        res = reconcile_declared_service(
            profile,
            "retire",
            DeclaredServiceTarget(label=candidate, plist_dir=plist_dir or target_dir, allow_undeclared_retire=True),
            dry_run=check,
            runner=runner,
        )
        if res.status == "changed":
            removed.append(candidate)
        elif res.status in ("failed", "deferred"):
            errors.extend(res.errors or (f"{candidate}: deferred",))
    if errors:
        return "failed", "; ".join(errors)
    if not removed:
        return "ok", f"{label or suffix} {'is not installed' if check else 'was not installed'}"
    verb = "would be removed" if check else "removed"
    return "changed", f"{', '.join(removed)} {verb}"


def _fallback_plist_dir(profile: Any, plist_dir: Path | None) -> Path:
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
    found = [
        p.stem for p in sorted(target_dir.glob("*.plist"))
        if not p.is_symlink() and p.is_file() and (p.stem == suffix or p.stem.endswith("." + suffix))
    ] if target_dir.is_dir() else []
    if found:
        return found
    return [suffix if "." in suffix else f"org.macos-platform.{suffix}"]
