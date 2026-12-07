"""macctl: observe, reconcile, and diagnose a declarative host profile."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from mpcore.fs import file_lock, stat_passive
from mpcore.launchd import (
    DEFAULT_DAEMON_DIR,
    ServiceSpec,
    privileged_install_steps,
    privileged_uninstall_steps,
    render_runbook,
    retire_legacy_services,
    stage_system_plist,
)
from mpcore.reconcile import Reconciler
from mpcore.resource import ManifestError
from mpcli.cli_support import ProfilePath
from mpcli.machine import update_lock_path
from mpcli.manifest import RunnerFn, build_adapters, declared_formulae, load_profile
from mphost.settings import expand

app = typer.Typer(name="mactrl", no_args_is_help=True, pretty_exceptions_show_locals=False)
_Result = dict[str, Any]
_Command = Literal["plan", "check", "apply", "status", "doctor"]


def _observe(
    command: _Command, path: Path, *, runner: RunnerFn | None = None,
    dry_run: bool = False, allow_prune: bool = False,
) -> _Result:
    profile = load_profile(path)
    pairs = build_adapters(profile, runner=runner)
    reconciler = Reconciler()
    results: list[_Result] = []
    if command == "status":
        for adapter, _ in pairs:
            items = [{"id": item.id, "managed": item.managed,
                      "observed": item.desired_state is not None} for item in adapter.inspect()]
            results.append({"adapter_name": adapter.name, "items": items})
        return {"adapters": results}
    if command == "apply" and not dry_run:
        if not pairs:
            return {"ok": True, "dry_run": False, "reports": []}
        with file_lock(update_lock_path(profile)):
            return _apply_pairs(profile, pairs, reconciler, allow_prune)
    changes = False
    for adapter, desired in pairs:
        plan = reconciler.plan(adapter, desired, allow_prune=allow_prune)
        changes |= plan.has_changes
        results.append(plan.model_dump(mode="json", exclude={"actions": {"__all__": {"payload"}}}))
    return {"has_changes": changes, "plans": results}


def _retired_labels_for(profile: Any, desired: list[Any]) -> list[str]:
    mapping = getattr(profile, "service_retired_labels", None) or {}
    if not mapping:
        return []
    labels: list[str] = []
    seen: set[str] = set()
    for item in desired:
        for retired in mapping.get(item.id, ()):
            if retired not in seen:
                seen.add(retired)
                labels.append(retired)
    return labels


def _present_system_retired_labels(adapter: Any, labels: list[str]) -> tuple[Path, list[str]]:
    plist_dir = Path(getattr(adapter, "_plist_dir", DEFAULT_DAEMON_DIR))
    present: list[str] = []
    for label in labels:
        plist_path = plist_dir / f"{label}.plist"
        if plist_path.is_symlink() or plist_path.exists():
            present.append(label)
    return plist_dir, present


def _apply_pairs(profile: Any, pairs: list[Any], reconciler: Reconciler, allow_prune: bool) -> _Result:
    results: list[_Result] = []
    for adapter, desired in pairs:
        raw_domain = str(getattr(adapter, "domain", ""))
        if raw_domain == "system":
            # System daemons are check-only: changes go to the operator's privileged runbook.
            results.append(_system_runbook(
                profile,
                reconciler.plan(adapter, desired, allow_prune=allow_prune),
                desired,
                adapter=adapter,
            ))
            continue
        retired_applied: list[dict[str, str]] = []
        if raw_domain.startswith("gui"):
            retired_labels = _retired_labels_for(profile, desired)
            if retired_labels:
                acted = retire_legacy_services(adapter, retired_labels, dry_run=False)
                retired_applied = [{"id": label, "op": "retire"} for label in acted]
        report = reconciler.apply(adapter, desired, allow_prune=allow_prune)
        results.append({
            "adapter_name": report.adapter_name,
            "verified": report.verified,
            "errors": report.errors,
            "applied": [*retired_applied, *({"id": action.id, "op": action.op} for action in report.applied)],
        })
        if not report.verified:
            break
    return {"ok": all(result["verified"] for result in results), "dry_run": False, "reports": results}


def _system_runbook(profile: Any, plan: Any, desired: list[Any], *, adapter: Any = None) -> _Result:
    specs = {item.id: item.desired_state for item in desired}
    steps = []
    retired_labels = _retired_labels_for(profile, desired)
    if retired_labels:
        daemon_dir, present_retired = _present_system_retired_labels(adapter, retired_labels)
        for label in present_retired:
            steps += privileged_uninstall_steps(
                ServiceSpec(label=label, program_arguments=["/usr/bin/true"], domain="system"),
                daemon_dir=str(daemon_dir),
            )
    for action in plan.actions:
        if action.op in ("add", "update") and action.id in specs:
            staged = stage_system_plist(specs[action.id], expand(profile.host.staging_dir))
            steps += privileged_install_steps(specs[action.id], staged)
        elif action.op == "remove":
            spec = specs.get(action.id) or ServiceSpec(label=action.id, program_arguments=["/usr/bin/true"],
                                                       domain="system")
            steps += privileged_uninstall_steps(spec)
    pending = bool(steps)
    return {"adapter_name": plan.adapter_name, "verified": not pending, "applied": [],
            "errors": ["System-domain jobs change only through the privileged runbook."] if pending else [],
            "privileged_runbook": render_runbook(steps) if pending else ""}


def run_plan(path: Path, *, allow_prune: bool = False, runner: RunnerFn | None = None) -> _Result:
    """Return an observation-based plan without executing it."""
    return _observe("plan", path, runner=runner, allow_prune=allow_prune)


def run_check(path: Path, *, runner: RunnerFn | None = None) -> _Result:
    """Report drift without changing resources or proposing removal of extras."""
    plan = run_plan(path, runner=runner)
    return {"converged": not plan["has_changes"], **plan}


def run_apply(
    path: Path, *, dry_run: bool = False, allow_prune: bool = False, runner: RunnerFn | None = None,
) -> _Result:
    """Apply and verify changes, or return an unapplied preview."""
    result = _observe("apply", path, runner=runner, dry_run=dry_run, allow_prune=allow_prune)
    return {"dry_run": True, **result} if dry_run else result


def run_status(path: Path, *, runner: RunnerFn | None = None) -> _Result:
    """Return only observed adapter state, not desired resource payloads."""
    return _observe("status", path, runner=runner)


def run_services_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> Any:
    """Sync-time phase reconciling declared user LaunchAgents and reporting system LaunchDaemon runbooks."""
    from mpcli.phases import PhaseResult

    # Convert mpcli runner signature `(argv, *, env, capture, timeout)` to LaunchdAdapter's `(argv)` if needed.
    adapted_runner: RunnerFn | None = None
    if runner is not None:
        def _run_launchd(argv: Any) -> Any:
            return runner(list(argv), capture=True, timeout=60)
        adapted_runner = _run_launchd

    pairs = [
        (adapter, desired)
        for adapter, desired in build_adapters(profile, runner=adapted_runner)
        if getattr(adapter, "domain", None) == "system" or str(getattr(adapter, "domain", "")).startswith("gui")
    ]
    if not pairs:
        return PhaseResult(name="services", status="ok", message="No enabled services declared.")
    reconciler = Reconciler()
    actions: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []
    runbooks: list[str] = []
    changed = False

    for adapter, desired in pairs:
        raw_domain = str(getattr(adapter, "domain", "gui"))
        domain = "system" if raw_domain == "system" else "gui"
        retired_labels = _retired_labels_for(profile, desired)
        plan = reconciler.plan(adapter, desired, allow_prune=False)
        if dry_run:
            if domain == "gui" and retired_labels:
                for label in retire_legacy_services(adapter, retired_labels, dry_run=True):
                    actions.append(f"retire {domain} service {label}")
            elif domain == "system" and retired_labels:
                _, present_retired = _present_system_retired_labels(adapter, retired_labels)
                for label in present_retired:
                    actions.append(f"retire {domain} service {label}")
            for act in plan.actions:
                if act.op != "noop":
                    actions.append(f"{act.op} {domain} service {act.id}")
            continue
        if domain == "system":
            _, present_retired = _present_system_retired_labels(adapter, retired_labels) if retired_labels else (Path(DEFAULT_DAEMON_DIR), [])
            if plan.has_changes or present_retired:
                rb = _system_runbook(profile, plan, desired, adapter=adapter)
                if rb.get("privileged_runbook"):
                    runbooks.append(str(rb["privileged_runbook"]))
                    warnings.append(
                        f"System LaunchDaemon changes require sudo (runbook staged under {profile.host.staging_dir})."
                    )
            continue
        if retired_labels:
            acted_retired = retire_legacy_services(adapter, retired_labels, dry_run=False)
            for label in acted_retired:
                actions.append(f"retire {domain} service {label}")
                changed = True
        if not plan.has_changes:
            continue
        report = reconciler.apply(adapter, desired, allow_prune=False)
        for act in report.applied:
            actions.append(f"{act.op} {domain} service {act.id}")
            changed = True
        if not report.verified:
            errors.extend(report.errors or [f"{report.adapter_name} failed post-apply verification."])

    details = {"privileged_runbook": "\n\n".join(runbooks)} if runbooks else {}
    if errors:
        return PhaseResult(
            name="services",
            status="failed",
            message="; ".join(errors),
            actions=tuple(actions),
            warnings=tuple(warnings),
            details=details,
            exit_code=1,
        )
    status = "changed" if (changed or (dry_run and actions)) else "ok"
    return PhaseResult(
        name="services",
        status=status,
        actions=tuple(actions),
        warnings=tuple(warnings),
        details=details,
    )


def _check_cloud_prefix(value: str) -> str | None:
    path = Path(value).expanduser()
    home = Path.home()
    roots = (
        home / "Desktop",
        home / "Documents",
        home / "Library" / "Mobile Documents",
        home / "Library" / "CloudStorage",
    )
    lexical = path.absolute()
    physical = path.resolve()
    cloud_error = "Must not be inside Desktop, Documents, Mobile Documents, or CloudStorage."
    candidates = [tuple(part.casefold() for part in candidate.parts) for candidate in (lexical, physical)]
    identities: set[tuple[int, int]] = set()
    for root in roots:
        for spelling in (root, root.resolve()):
            prefix = tuple(part.casefold() for part in spelling.parts)
            if any(parts[:len(prefix)] == prefix for parts in candidates):
                return cloud_error
        try:
            info = root.stat()
        except FileNotFoundError:
            continue
        identities.add((info.st_dev, info.st_ino))
    if "mobile documents" in candidates[1]:
        return cloud_error
    if identities:
        for ancestor in dict.fromkeys((lexical, *lexical.parents, physical, *physical.parents)):
            try:
                info = ancestor.stat()
            except FileNotFoundError:
                continue
            if (info.st_dev, info.st_ino) in identities:
                return cloud_error
    return None


def _check_root(value: str) -> str | None:
    cloud_error = _check_cloud_prefix(value)
    if cloud_error is not None:
        return cloud_error
    physical = Path(value).expanduser().resolve()
    metadata = stat_passive(physical)
    if metadata.status not in {"ok", "missing"} or (metadata.status == "ok" and not metadata.is_dir):
        return "Must be a local directory or a path that can be created on local storage."
    return None


def _has_unexpanded_home(value: str) -> bool:
    if value == "~" or value.startswith("~/") or "$HOME" in value or "${HOME}" in value:
        return True
    if "=" in value:
        _, rhs = value.split("=", 1)
        if rhs == "~" or rhs.startswith("~/") or "$HOME" in rhs or "${HOME}" in rhs:
            return True
    return False


def _check_service_paths(profile: Any) -> list[_Result]:
    enabled = {None, *profile.enabled_modules}
    findings: list[_Result] = []
    for spec in profile.services:
        if profile.service_modules.get(spec.label) not in enabled:
            continue
        if spec.plist_dir is not None:
            problem = _check_root(spec.plist_dir)
            if problem is not None:
                findings.append({"check": f"service:{spec.label}:plist_dir", "ok": False, "message": problem})
        for field_name in ("working_directory", "stdout_path", "stderr_path"):
            raw_val = getattr(spec, field_name)
            if raw_val is None:
                continue
            if _has_unexpanded_home(raw_val):
                findings.append({
                    "check": f"service:{spec.label}:{field_name}",
                    "ok": False,
                    "message": "launchd does not expand '~' or '$HOME'; use an absolute local path.",
                })
                continue
            target_dir = raw_val if field_name == "working_directory" else str(Path(raw_val).parent)
            problem = _check_root(target_dir)
            if problem is not None:
                findings.append({"check": f"service:{spec.label}:{field_name}", "ok": False, "message": problem})
        for idx, watch_path in enumerate(spec.watch_paths):
            check_name = f"service:{spec.label}:watch_paths[{idx}]"
            if _has_unexpanded_home(watch_path):
                findings.append({
                    "check": check_name,
                    "ok": False,
                    "message": "launchd does not expand '~' or '$HOME' in WatchPaths; use an absolute local path.",
                })
                continue
            if not Path(watch_path).is_absolute():
                findings.append({
                    "check": check_name,
                    "ok": False,
                    "message": "launchd requires absolute paths in WatchPaths.",
                })
                continue
            try:
                problem = _check_cloud_prefix(watch_path) or _check_root(str(Path(watch_path).parent))
            except (OSError, RuntimeError, ValueError):
                problem = "Could not resolve the WatchPaths location."
            if problem is not None:
                findings.append({"check": check_name, "ok": False, "message": problem})
        executable = spec.program or (spec.program_arguments[0] if spec.program_arguments else None)
        if executable is not None and not Path(executable).is_absolute():
            findings.append({
                "check": f"service:{spec.label}:program",
                "ok": False,
                "message": "launchd needs an absolute executable path in Program or ProgramArguments[0].",
            })
        if any(_has_unexpanded_home(arg) for arg in spec.program_arguments):
            findings.append({
                "check": f"service:{spec.label}:program_arguments",
                "ok": False,
                "message": "launchd does not expand '~' or '$HOME' in ProgramArguments; use absolute paths.",
            })
    return findings


def run_doctor(path: Path, *, runner: RunnerFn | None = None) -> _Result:
    """Validate the schema and inspect runtime root locations without running commands."""
    try:
        profile = load_profile(path)
    except ManifestError as exc:
        return {"ok": False, "findings": [{"check": "profile", "ok": False, "message": str(exc)}]}
    findings: list[_Result] = [{"check": "profile", "ok": True, "message": "Valid profile schema."}]
    for field in ("state_dir", "cache_dir"):
        try:
            problem = _check_root(getattr(profile, field))
        except (OSError, RuntimeError, ValueError):
            problem = "Could not resolve the runtime root."
        findings.append({"check": field, "ok": problem is None, "message": problem or "Local root accepted."})
    findings.extend(_check_service_paths(profile))
    findings.extend(_check_brew_source(profile))
    return {"ok": all(finding["ok"] for finding in findings), "findings": findings}


def _check_brew_source(profile: Any) -> list[_Result]:
    """homebrew.toml is the one Homebrew list; packages.brew next to it and dangling gates are findings."""
    try:
        formulae = declared_formulae(profile)
    except (ManifestError, OSError, ValueError) as exc:
        return [{"check": "packages:brew", "ok": False, "message": f"homebrew.toml is invalid: {exc}"}]
    findings: list[_Result] = []
    has_toml = bool(
        profile.machine.packages_dir and (Path(profile.machine.packages_dir) / "homebrew.toml").is_file()
    )
    if has_toml and profile.packages.get("brew"):
        findings.append({"check": "packages:brew", "ok": False, "message":
                         "packages.brew is superseded by homebrew.toml; remove it (gates stay in package_modules)."})
    known = set(formulae or ()) | set(profile.packages.get("brew", []))
    dangling = sorted(key for key in profile.package_modules if key.startswith("brew:") and key[5:] not in known)
    if dangling:
        findings.append({"check": "package_modules", "ok": False,
                         "message": f"Gates name undeclared formulae: {', '.join(dangling)}."})
    return findings


def _emit(result: _Result, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(result))
        return
    for section, value in result.items():
        if isinstance(value, list):
            typer.echo(f"{section}:")
            for entry in value:
                if "check" in entry:
                    status = "ok" if entry["ok"] else "error"
                    typer.echo(f"  {entry['check']} ({status}): {entry['message']}")
                else:
                    typer.echo(f"  {entry['adapter_name']}:")
                    for field, detail in entry.items():
                        if field != "adapter_name":
                            typer.echo(f"    {field}: {json.dumps(detail)}")
        else:
            typer.echo(f"{section}: {json.dumps(value)}")


_Profile = ProfilePath
_Json = Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")]
_Prune = Annotated[bool, typer.Option("--allow-prune", help="Allow removal of explicitly owned extras.")]
_DryRun = Annotated[bool, typer.Option("--dry-run", help="Show the changes without applying them.")]
_HANDLERS = {"plan": run_plan, "check": run_check, "apply": run_apply, "status": run_status, "doctor": run_doctor}


def _dispatch(command: _Command, ctx: typer.Context, profile: Path, json_output: bool, **options: Any) -> None:
    try:
        result = _HANDLERS[command](profile, runner=ctx.obj, **options)
    except (ManifestError, OSError, RuntimeError, ValueError) as exc:
        if json_output:
            typer.echo(json.dumps({"error": str(exc)}))
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(2) from None
    _emit(result, json_output)
    if result.get("ok") is False or result.get("converged") is False:
        raise typer.Exit(1)


@app.command("plan")
def _plan(ctx: typer.Context, profile: _Profile, allow_prune: _Prune = False, json_output: _Json = False) -> None:
    """Show the changes needed to converge."""
    _dispatch("plan", ctx, profile, json_output, allow_prune=allow_prune)


@app.command("check")
def _check(ctx: typer.Context, profile: _Profile, json_output: _Json = False) -> None:
    """Exit with status 1 when the profile has drifted."""
    _dispatch("check", ctx, profile, json_output)


@app.command("apply")
def _apply(
    ctx: typer.Context, profile: _Profile, dry_run: _DryRun = False,
    allow_prune: _Prune = False, json_output: _Json = False,
) -> None:
    """Apply declared changes and verify the result."""
    _dispatch("apply", ctx, profile, json_output, dry_run=dry_run, allow_prune=allow_prune)


@app.command("status")
def _status(ctx: typer.Context, profile: _Profile, json_output: _Json = False) -> None:
    """Show observed state without making changes."""
    _dispatch("status", ctx, profile, json_output)


@app.command("doctor")
def _doctor(ctx: typer.Context, profile: _Profile, json_output: _Json = False) -> None:
    """Validate the profile and check its runtime root locations."""
    _dispatch("doctor", ctx, profile, json_output)


def _register_machine_commands() -> None:
    from mpcli import commands, host, migrate, shell, toolchains
    from mpcli.installers import apps, fonts, hammerspoon

    for module in (commands, toolchains, shell, host, migrate, apps, fonts, hammerspoon):
        module.register_commands(app)


_register_machine_commands()
