"""Entry points run by launchd jobs: the keeper (folder access, retired anchors) and the one-shot tmux migration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time

import typer

from mpcore.launchd import LaunchdAdapter, ServiceSpec
from mpcore.paths import state_dir
from mpcore.tmux import TmuxTarget, probe_server_pid

from mphost.anchors import (
    executable_path,
    process_table,
    remove_retired_app,
    responsible_pid,
    summarize_dependents,
    tree_descendants,
)
from mphost.folder_access import (
    FolderAccess,
    check_folder_access,
    guard_folder_access,
    programs_without_file,
    refused_in_tmux,
)
from mphost.keeper import keeper_step
from mphost.restart_stale import stale_executable
from mphost.settings import expand, load_host_settings
from mphost.tmux_migrate import TmuxMigration

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)


def _tmux_settings(settings_file: Path):
    settings = load_host_settings(settings_file)
    if settings.tmux is None:
        raise typer.BadParameter("the host settings declare no tmux anchor job")
    return settings


@app.command()
def keeper(settings_file: Path = typer.Option(..., "--settings", exists=True, dir_okay=False)) -> None:
    """Keep the tmux tree able to read protected folders, and boot out retired anchor jobs nothing depends on."""
    settings = _tmux_settings(settings_file)
    tmux = settings.tmux
    adapter = LaunchdAdapter(expand(tmux.plist_dir), managed_labels=tmux.retired_labels)
    applications = settings.anchor.app.parent
    table = process_table()
    target = TmuxTarget(socket=tmux.socket)

    def _live_tmux_owner() -> int | None:
        server = probe_server_pid(target, tmux_bin=tmux.tmux_bin).pid
        return responsible_pid(server) if server is not None else None

    def _folder_access(retry: bool) -> FolderAccess:
        return check_folder_access(
            settings.anchor.bundle_id, probe=lambda: refused_in_tmux(target, tmux_bin=tmux.tmux_bin), home=Path.home(),
            retry=retry, suspects=lambda: programs_without_file(_live_tmux_owner(), table),
        )

    access = guard_folder_access(settings.anchor.display_name, state_dir() / "daemon-health", check=_folder_access)
    if access.state not in ("ok", "unknown"):
        suspects = f"; running without a file on disk: {', '.join(access.suspects)}" if access.suspects else ""
        typer.echo(f"{time.strftime('%F %T')} folder access {access.state}: {', '.join(access.folders)}{suspects}")

    outcomes = keeper_step(
        tmux.retired_labels,
        tmux.label,
        adapter=adapter,
        dependents=lambda pid: summarize_dependents(pid, table),
        executable_of=executable_path,
        successor_app=settings.anchor.app,
        remove_app=lambda app_path, keep: remove_retired_app(app_path, keep=keep, applications_dir=applications,
                                                             table=table),
        descendants=lambda pid: tree_descendants(pid, table),
        tmux_owner_pid=_live_tmux_owner,
    )
    for outcome in outcomes:
        typer.echo(f"{outcome.label}: {outcome.state}{(' - ' + outcome.detail) if outcome.detail else ''}")


@app.command("stale-pid")
def stale_pid(
    pid: int = typer.Argument(..., min=1, help="PID to test; exit 0 when its executing file was deleted or replaced."),
) -> None:
    """Exit 0 when PID is running a deleted or replaced executable, else 1."""
    raise typer.Exit(0 if stale_executable(pid) is not None else 1)


@app.callback(invoke_without_command=True)
def _root_options(
    ctx: typer.Context,
    check_stale_pid: int | None = typer.Option(
        None, "--stale-pid", min=1,
        help="Exit 0 when PID is running a deleted or replaced executable, else 1.",
    ),
) -> None:
    if check_stale_pid is not None:
        if ctx.invoked_subcommand is not None:
            raise typer.BadParameter("--stale-pid cannot be combined with a subcommand")
        raise typer.Exit(0 if stale_executable(check_stale_pid) is not None else 1)
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


@app.command("tmux-migrate")
def tmux_migrate(
    settings_file: Path = typer.Option(..., "--settings", exists=True, dir_okay=False),
    job_file: Path = typer.Option(..., "--job", exists=True, dir_okay=False,
                                  help="JSON ServiceSpec of the tmux anchor job as declared in the profile."),
    run_here: bool = typer.Option(False, "--run-here", help="Migrate in this process (only under the anchor job)."),
) -> None:
    """Move the tmux server onto its anchor job and reopen every noted window."""
    if not run_here:
        raise typer.BadParameter("run through the one-shot migration job; pass --run-here only inside it")
    if os.environ.get("TMUX"):
        raise typer.BadParameter("refusing to stop the tmux server from inside one of its panes")
    settings = _tmux_settings(settings_file)
    job = ServiceSpec.model_validate(json.loads(job_file.read_text()))
    adapter = LaunchdAdapter(expand(settings.tmux.plist_dir), anchor_executables=[str(settings.anchor.executable)],
                             force_reload=[job.label])
    report = TmuxMigration(settings.tmux, job, adapter=adapter, log=lambda line: typer.echo(line)).run()
    raise typer.Exit(0 if report.ok else 1)


if __name__ == "__main__":
    app()
