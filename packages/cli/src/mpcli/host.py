"""macctl commands for the TCC anchor app, anchored tmux migration, and stale restarts (mphost)."""

from __future__ import annotations

from pathlib import Path
import sys
from typing import Annotated, Any

import typer

from mpcore.fs import write_file_locked
from mpcore.launchd import LaunchdAdapter, ServiceSpec
from mpcli.cli_support import (
    ConfigDirOption,
    DryRunFlag,
    JsonFlag,
    OptionalProfilePath,
    echo_result,
    exit_for,
    fail,
    load_or_exit,
    resolve_profile_arg,
    runner_from,
)
from mpcli.machine import machine_context, stable_executable
from mpcli.phases import PhaseResult, coerce_result
from mphost.anchor_app import inspect_anchor_app, install_anchor_app, probe_full_disk_access
from mphost.phase import plist_dir_for, run_phase as run_host_phase, run_stale_phase
from mphost.restart_stale import running_executable, stale_executable
from mphost.settings import HOST_SETTINGS_FILE, expand, host_dir
from mphost.tmux_migrate import migration_job_spec, run_migration_job

ANCHOR_ACTIONS = ("ensure", "install", "check", "probe", "rebuild", "tmux-rebuild")


def _probe_fda(settings: Any, runner: Any):
    factory = (lambda workdir: LaunchdAdapter(workdir, runner=runner)) if runner is not None else None
    return probe_full_disk_access(settings, adapter_factory=factory)


def anchor_action(profile: Any, action: str, *, runner: Any = None, dry_run: bool = False) -> PhaseResult:
    """ensure: install when missing and probe (legacy `host`); install; check: inspect only;
    probe: Full Disk Access probe; rebuild: re-sign deliberately (needs a new grant);
    tmux-rebuild: legacy alias forwarding to `tmux_migration`."""
    if action not in ANCHOR_ACTIONS:
        raise ValueError(f"Unknown anchor action {action!r}; expected one of {', '.join(ANCHOR_ACTIONS)}.")
    if action == "tmux-rebuild":
        return tmux_migration(profile, runner=runner, dry_run=dry_run)
    settings = profile.host.anchor
    kwargs = {} if runner is None else {"runner": runner}
    if action == "ensure":
        adapter_factory = (lambda path: LaunchdAdapter(path, runner=runner)) if runner is not None else None
        if adapter_factory is not None:
            kwargs["adapter_factory"] = adapter_factory
        return coerce_result("host", run_host_phase(profile, dry_run=dry_run, **kwargs))
    if action in ("install", "rebuild"):
        outcome = install_anchor_app(settings, rebuild=action == "rebuild", **kwargs)
        return PhaseResult(name="host", status="changed" if outcome.changed else "ok", message=outcome.message)
    if action == "probe":
        probe = _probe_fda(settings, runner)
        return PhaseResult(name="host", status="ok" if probe.verdict == "granted" else "failed", message=probe.detail)
    status = inspect_anchor_app(settings, **kwargs)
    problems = []
    if not status.exists:
        problems.append(f"{settings.app} is not installed")
    elif not status.signature_valid:
        problems.append(f"{settings.app} has an invalid signature")
    notes = [] if status.payload_matches is not False else [f"{settings.app} differs from the packaged payload (kept)"]
    return PhaseResult(name="host", status="failed" if problems else "ok", message="; ".join(problems),
                       warnings=tuple(notes), details={"identifier": status.identifier, "cdhash": status.cdhash})


def run_host_check(profile: Any, *, dry_run: bool, runner: Any = None) -> PhaseResult:
    """`mactrl host --check` read-only probe: anchor present and signed, Full Disk Access probed,
    tmux anchoring and retired anchors reported. Never installs, rebuilds, or removes anything."""
    inspected = anchor_action(profile, "check", runner=runner)
    problems = [inspected.message] if inspected.failed else []
    notes: list[str] = []
    if not inspected.failed and not dry_run:
        probe = _probe_fda(profile.host.anchor, runner)
        (notes if probe.verdict == "granted" else problems).append(probe.detail)
    kwargs: dict[str, Any] = {}
    if runner is not None:
        kwargs["runner"] = runner
        kwargs["adapter_factory"] = lambda path: LaunchdAdapter(path, runner=runner)
    # A dry-run host phase reports tmux and retired-anchor state without installing or probing.
    report = run_host_phase(profile, dry_run=True, **kwargs)
    notes += [note for note in report.notes if not note.startswith("would install")]
    return PhaseResult(name="host", status="failed" if problems else "ok", message="; ".join(problems),
                       actions=tuple(notes), warnings=inspected.warnings)


def run_host_sync(profile: Any, *, dry_run: bool, runner: Any = None) -> PhaseResult:
    """Sync-time host phase: install the TCC anchor ONLY when absent on a fresh Mac (never re-signs
    an existing bundle), then run the Full Disk Access and tmux-anchoring probe."""
    kwargs: dict[str, Any] = {}
    if runner is not None:
        kwargs["runner"] = runner
    status = inspect_anchor_app(profile.host.anchor, **kwargs)
    actions: list[str] = []
    warnings: list[str] = []
    if not status.exists:
        if dry_run:
            actions.append(f"install TCC anchor {profile.host.anchor.app} from {profile.host.anchor.payload}")
            return PhaseResult(name="host", status="changed", actions=tuple(actions))
        try:
            outcome = install_anchor_app(profile.host.anchor, rebuild=False, **kwargs)
            if outcome.message:
                actions.append(outcome.message)
        except (OSError, RuntimeError, ValueError) as exc:
            return PhaseResult(name="host", status="failed", message=str(exc), actions=tuple(actions), exit_code=1)
    checked = run_host_check(profile, dry_run=dry_run, runner=runner)
    return checked.model_copy(
        update={
            "status": "changed" if (actions and checked.status == "ok") else checked.status,
            "actions": (*actions, *checked.actions),
            "warnings": (*warnings, *checked.warnings),
        }
    )


def tmux_job(profile: Any) -> ServiceSpec:
    """The profile's tmux anchor job (label from host.tmux), enriched with canonical MACTRL_* env."""
    from mpcli.manifest import profile_env

    tmux = profile.host.tmux
    if tmux is None:
        raise ValueError("host.yaml declares no tmux anchor job.")
    user_env = profile_env(profile)
    for spec in profile.services:
        if spec.label == tmux.label:
            if spec.domain == "gui" and user_env:
                return spec.model_copy(update={"environment_variables": {**user_env, **spec.environment_variables}})
            return spec
    raise ValueError(f"The profile declares no service {tmux.label!r}.")


def tmux_migration(profile: Any, *, runner: Any = None, dry_run: bool = False) -> PhaseResult:
    """Write the tmux job JSON, then run the one-shot migration job under the anchor and wait for it."""
    tmux = profile.host.tmux
    job = tmux_job(profile)
    directory = host_dir(profile)
    settings_file = directory / HOST_SETTINGS_FILE if directory is not None else None
    if settings_file is None or not settings_file.is_file():
        raise ValueError("The migration job needs the host settings file (machine.host_dir/host.yaml).")
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    state = ctx.state_dir / "host"
    job_file, log_path = state / "tmux-job.json", state / "tmux-migrate.log"
    spec = migration_job_spec(
        tmux, anchor_executable=str(profile.host.anchor.executable), python=str(stable_executable(Path(sys.executable))),
        settings_file=str(settings_file), job_file=str(job_file), log_path=str(log_path),
        environment=dict(job.environment_variables))
    if dry_run:
        return PhaseResult(name="tmux-migrate", status="changed",
                           actions=(f"run {spec.label}: {' '.join(spec.program_arguments)}",))
    write_file_locked(job_file, job.model_dump_json().encode("utf-8"), file_mode=0o600)
    adapter = LaunchdAdapter(expand(tmux.plist_dir), runner=runner,
                             anchor_executables=[str(profile.host.anchor.executable)])
    ok = run_migration_job(spec, adapter=adapter, log_path=log_path)
    return PhaseResult(name="tmux-migrate", status="changed" if ok else "failed",
                       message=f"Migration log: {log_path}")


def restart_stale_action(profile: Any | None, *, dry_run: bool = False, stale_pid: int | None = None,
                         runner: Any = None) -> PhaseResult:
    """Check one PID for a replaced executable (exit 0 when stale, 1 when intact) or restart stale services."""
    if stale_pid is not None:
        exe = (lambda pid: running_executable(pid, runner)) if runner is not None else running_executable
        path = stale_executable(stale_pid, exe)
        if path:
            return PhaseResult(name="restart-stale", status="ok", message=f"pid {stale_pid} runs replaced {path}",
                               details={"pid": stale_pid, "stale": True, "executable": path})
        return PhaseResult(name="restart-stale", status="failed", exit_code=1,
                           message=f"pid {stale_pid} executable is intact or unreadable",
                           details={"pid": stale_pid, "stale": False})
    if profile is None:
        raise ValueError("Set MACTRL_PROFILE or pass --profile.")
    kwargs: dict[str, Any] = {}
    if runner is not None:
        kwargs["runner"] = runner
        anchors = {str(profile.host.anchor.executable)}
        kwargs["adapter_for"] = lambda spec: LaunchdAdapter(
            plist_dir_for(profile, spec), runner=runner,
            anchor_executables=anchors, domain=spec.domain)
    return coerce_result("restart-stale", run_stale_phase(profile, dry_run=dry_run, **kwargs))


_Action = Annotated[str, typer.Argument(help="ensure, install, check, probe, rebuild, or tmux-rebuild.")]


def _run_anchor_cli(
    ctx: typer.Context,
    *,
    action: str,
    profile: Path | None,
    config_dir: Path | None,
    check_flag: bool,
    dry_run: bool,
    json_output: bool,
    host_check_semantics: bool = False,
) -> None:
    target = resolve_profile_arg(profile, config_dir, json_output=json_output)
    loaded = load_or_exit(target, json_output=json_output)
    try:
        if check_flag and host_check_semantics:
            result = run_host_check(loaded, dry_run=dry_run, runner=runner_from(ctx))
        else:
            result = anchor_action(loaded, "check" if check_flag else action, runner=runner_from(ctx), dry_run=dry_run)
    except (OSError, RuntimeError, ValueError) as exc:
        fail(str(exc), json_output=json_output, code=1)
    echo_result(result, json_output=json_output, dry_run=dry_run)
    exit_for(result)


def _run_tmux_migrate_cli(
    ctx: typer.Context,
    *,
    profile: Path | None,
    config_dir: Path | None,
    dry_run: bool,
    json_output: bool,
) -> None:
    target = resolve_profile_arg(profile, config_dir, json_output=json_output)
    loaded = load_or_exit(target, json_output=json_output)
    try:
        result = tmux_migration(loaded, runner=runner_from(ctx), dry_run=dry_run)
    except (OSError, RuntimeError, ValueError) as exc:
        fail(str(exc), json_output=json_output, code=1)
    echo_result(result, json_output=json_output, dry_run=dry_run)
    exit_for(result)


def _run_restart_stale_cli(
    ctx: typer.Context,
    *,
    profile: Path | None,
    config_dir: Path | None,
    stale_pid: int | None,
    dry_run: bool,
    json_output: bool,
) -> None:
    loaded = None
    if stale_pid is None:
        target = resolve_profile_arg(profile, config_dir, json_output=json_output)
        loaded = load_or_exit(target, json_output=json_output)
    try:
        result = restart_stale_action(loaded, dry_run=dry_run, stale_pid=stale_pid, runner=runner_from(ctx))
    except (OSError, RuntimeError, ValueError) as exc:
        fail(str(exc), json_output=json_output, code=1)
    echo_result(result, json_output=json_output, dry_run=dry_run)
    exit_for(result)


def register_commands(app: typer.Typer) -> None:
    """Register the `host` command group (`ensure`, `check`, `install`, `probe`, `rebuild`, `tmux`, `tmux-migrate`, `restart-stale`) plus hidden legacy aliases."""
    from mpcli.cli_support import PASSTHROUGH
    from mpcli.phases import TargetUnavailable, resolve_target

    host_app = typer.Typer(
        name="host",
        help="Manage the TCC anchor app, tmux anchoring, and stale service restarts.",
    )

    @host_app.callback(invoke_without_command=True)
    def _host_default(
        ctx: typer.Context,
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        check: Annotated[bool, typer.Option("--check", help="Full read-only host check (anchor, FDA, tmux).")] = False,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
    ) -> None:
        if ctx.invoked_subcommand is not None:
            return
        _run_anchor_cli(
            ctx,
            action="ensure",
            profile=profile,
            config_dir=config_dir,
            check_flag=check,
            dry_run=dry_run,
            json_output=json_output,
            host_check_semantics=True,
        )

    for sub_name, doc, hidden in (
        ("ensure", "Install the TCC anchor app if missing and run the host probe.", False),
        ("install", "Install the TCC anchor app once without re-signing an existing bundle.", False),
        ("check", "Inspect TCC anchor signature and Full Disk Access state (read-only).", False),
        ("probe", "Probe Full Disk Access for the TCC anchor app.", False),
        ("rebuild", "Deliberately re-sign the TCC anchor app (requires a new FDA grant).", False),
        ("tmux-rebuild", "Legacy alias for `host tmux-migrate`.", True),
    ):
        def _make_anchor_sub(action_name: str, description: str):
            def callback(
                ctx: typer.Context,
                profile: OptionalProfilePath = None,
                config_dir: ConfigDirOption = None,
                dry_run: DryRunFlag = False,
                json_output: JsonFlag = False,
            ) -> None:
                _run_anchor_cli(
                    ctx,
                    action=action_name,
                    profile=profile,
                    config_dir=config_dir,
                    check_flag=False,
                    dry_run=dry_run,
                    json_output=json_output,
                )
            callback.__doc__ = description
            return callback

        host_app.command(sub_name, hidden=hidden)(_make_anchor_sub(sub_name, doc))

    @host_app.command("tmux", context_settings=PASSTHROUGH)
    def _host_tmux(
        ctx: typer.Context,
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
    ) -> None:
        """Manage the anchored tmux server and configuration (`mphost`)."""
        target = resolve_profile_arg(profile, config_dir)
        loaded = load_or_exit(target)
        try:
            function = resolve_target("mphost.commands:macctl_command")
        except TargetUnavailable as exc:
            fail(f"tmux: {exc}", code=3)
        code = function(loaded, "tmux", list(ctx.args))
        raise typer.Exit(code if isinstance(code, int) else 0)

    def _make_tmux_migrate():
        def callback(
            ctx: typer.Context,
            profile: OptionalProfilePath = None,
            config_dir: ConfigDirOption = None,
            dry_run: DryRunFlag = False,
            json_output: JsonFlag = False,
        ) -> None:
            """Move the tmux server onto its anchor job (one-shot launchd job) and reopen its windows."""
            _run_tmux_migrate_cli(ctx, profile=profile, config_dir=config_dir, dry_run=dry_run, json_output=json_output)
        return callback

    host_app.command("tmux-migrate")(_make_tmux_migrate())
    app.command("tmux-migrate", hidden=True)(_make_tmux_migrate())

    def _make_restart_stale():
        def callback(
            ctx: typer.Context,
            profile: OptionalProfilePath = None,
            config_dir: ConfigDirOption = None,
            stale_pid: Annotated[int | None, typer.Option(
                "--stale-pid", help="Probe one PID: exit 0 if its executable was replaced, 1 otherwise.")] = None,
            dry_run: DryRunFlag = False,
            json_output: JsonFlag = False,
        ) -> None:
            """Restart declared services running replaced executables, or probe one PID with --stale-pid."""
            _run_restart_stale_cli(
                ctx,
                profile=profile,
                config_dir=config_dir,
                stale_pid=stale_pid,
                dry_run=dry_run,
                json_output=json_output,
            )
        return callback

    host_app.command("restart-stale")(_make_restart_stale())
    app.command("restart-stale", hidden=True)(_make_restart_stale())

    app.add_typer(host_app, name="host")

    # Hidden legacy top-level alias (`mactrl anchor ...`).
    @app.command("anchor", hidden=True)
    def _anchor_legacy(
        ctx: typer.Context,
        action: _Action = "check",
        profile: OptionalProfilePath = None,
        config_dir: ConfigDirOption = None,
        check: Annotated[bool, typer.Option("--check", help="Full read-only check (legacy flag).")] = False,
        dry_run: DryRunFlag = False,
        json_output: JsonFlag = False,
    ) -> None:
        """TCC anchor app: install once, check, probe Full Disk Access, rebuild, or tmux-rebuild."""
        _run_anchor_cli(
            ctx,
            action=action,
            profile=profile,
            config_dir=config_dir,
            check_flag=check,
            dry_run=dry_run,
            json_output=json_output,
        )

