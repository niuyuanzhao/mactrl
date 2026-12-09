"""The `macctl docker <command>` surface: the legacy docker-sync subcommands on top of ContainerManager."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from .lifecycle import ContainerManager, Ports, StepResult
from .phases import run_docker_phase
from .settings import module_enabled, profile_view, resolve_profile

PLUGIN_NAME = "docker"
COMMANDS = ("list", "doctor", "sync", "config", "install", "build", "pull", "up", "down", "logs", "ps", "locks",
            "unlock", "cleanup", "upgrade", "up-service", "sync-secrets", "frontdoor-recover", "bootstrap",
            "deploy-status", "deploy-continue", "deploy-cancel", "deploy-rollback", "legacy-shutdown",
            "migrate-legacy-data")
ExecFn = Callable[[str, list[str], dict[str, str]], object]


def _wants_help(argv: Sequence[str]) -> bool:
    for token in argv:
        if token == "--":
            return False
        if token in ("-h", "--help"):
            return True
    return False


def _parser(name: str, *, prog_prefix: str = "macctl docker") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{prog_prefix} {name}",
        exit_on_error=False,
        allow_abbrev=False,
    )
    if name in ("build", "pull", "up", "down"):
        parser.add_argument("stacks", nargs="*")
    elif name == "unlock":
        parser.add_argument("stacks", nargs="+")
    elif name in ("logs", "sync-secrets") or name.startswith("deploy-"):
        parser.add_argument("stack")
        if name == "logs":
            parser.add_argument("--no-follow", action="store_true")
            parser.add_argument("--tail", type=int, default=None)
    elif name == "up-service":
        parser.add_argument("stack")
        parser.add_argument("service")
    elif name == "bootstrap":
        parser.add_argument("stack")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--incumbent", default=None, help="Container currently publishing the public port.")
        mode.add_argument(
            "--fresh",
            action="store_true",
            help="Cold-start bootstrap when no legacy incumbent container is running.",
        )
    elif name == "cleanup":
        parser.add_argument("--light", action="store_true")
    elif name == "migrate-legacy-data":
        parser.add_argument("--plan", "--dry-run", dest="plan", action="store_true")
        parser.add_argument(
            "--clone",
            action="store_true",
            help="Non-destructive APFS CoW clone (retains legacy source directories for instant rollback).",
        )
    elif name == "upgrade":
        parser.add_argument("--dry-run", action="store_true")
    return parser


def _print_steps(steps: Sequence[StepResult], out: TextIO) -> None:
    for step in steps:
        out.write(f"[{step.status}] {step.name}{': ' + step.detail if step.detail else ''}\n")


def macctl_command(profile: object, name: str, argv: Sequence[str], *, ports: Ports | None = None,
                   home: Path | None = None, out: TextIO | None = None, err: TextIO | None = None,
                   exec_fn: ExecFn = os.execvpe) -> int:
    """Plug-in entry `macctl docker <subcommand> [args]`: `name` is the plug-in name, argv[0] the subcommand.

    Returns 0 on success, 1 on failure and 2 on usage errors.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    if name != PLUGIN_NAME:
        err.write(f"mpcontainers implements `macctl {PLUGIN_NAME}`, not `macctl {name}`.\n")
        return 2
    words = list(argv)
    if words and words[0] in ("-h", "--help"):
        out.write(f"usage: macctl {PLUGIN_NAME} <command> [args...]\n\nCommands: {', '.join(COMMANDS)}\n")
        return 0
    if not words or words[0] not in COMMANDS:
        given = f"Unknown docker command: {words[0]}. " if words else "A docker command is required. "
        err.write(f"{given}Commands: {', '.join(COMMANDS)}.\n")
        return 2
    name, argv = words[0], words[1:]
    parser = _parser(name)
    if _wants_help(argv):
        parser.print_help(out)
        return 0
    try:
        args = parser.parse_args(argv)
    except (argparse.ArgumentError, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code == 0:
            return 0
        err.write(f"macctl docker {name}: {exc}\n")
        return 2
    view = profile_view(profile)
    if not module_enabled(view):
        err.write("The containers module is not enabled in this profile.\n")
        return 1
    if name == "upgrade":
        result = run_docker_phase(view, dry_run=args.dry_run, ports=ports, home=home)
        _print_steps(result.steps, out)
        return 0 if result.ok else 1
    resolved = resolve_profile(view, home=home, environ=None if ports is None else ports.environ)
    try:
        with ContainerManager(resolved, ports) as manager:
            return _dispatch(manager, name, args, out, exec_fn)
    except (RuntimeError, OSError, ValueError) as exc:
        err.write(f"macctl docker {name}: {exc}\n")
        return 1


def _dispatch(manager: ContainerManager, name: str, args: argparse.Namespace, out: TextIO, exec_fn: ExecFn) -> int:
    if name == "list":
        out.write(f"Data root: {manager.resolved.data_root}\n\n")
        for row in manager.list_stacks():
            enabled = "enabled" if row["enabled"] else "disabled"
            out.write(f"{row['name']:<18} {row['policy']:<12} {enabled:<9} {row['status']:<16} {row['compose_file']}\n")
        return 0
    if name == "doctor":
        for key, value in manager.doctor().items():
            out.write(f"{key}: {value}\n")
        return 0
    if name == "locks":
        records = manager.locks()
        out.write(json.dumps(records, indent=2) + "\n" if records else "No reservations.\n")
        return 0
    if name == "ps":
        out.write(manager.ps())
        return 0
    if name == "logs":
        # The compose file path is absolute, so the project directory does not depend on the working directory.
        argv, env, _ = manager.logs_command(args.stack, follow=not args.no_follow, tail=args.tail)
        exec_fn(argv[0], argv, env)
        return 0
    if name == "migrate-legacy-data":
        plan = (
            manager.migration_plan(clone=args.clone)
            if args.plan
            else manager.migrate_legacy_data(clone=args.clone)
        )
        for step in plan.steps:
            out.write(f"{step.action:<22} {step.source} -> {step.target} ({step.detail})\n")
        return 0 if plan.ready else 1
    handlers: dict[str, Callable[[], list[StepResult] | StepResult]] = {
        "sync": manager.sync,
        "config": manager.sync_config,
        "install": manager.ensure_cli,
        "build": lambda: manager.build(args.stacks),
        "pull": lambda: manager.pull(args.stacks),
        "up": lambda: manager.up(args.stacks),
        "down": lambda: manager.down(args.stacks),
        "unlock": lambda: manager.unlock(args.stacks),
        "cleanup": lambda: manager.cleanup("light" if args.light else "deep"),
        "up-service": lambda: manager.up_service(args.stack, args.service),
        "sync-secrets": lambda: manager.project_secrets(args.stack),
        "frontdoor-recover": manager.frontdoor_recover,
        "bootstrap": lambda: manager.bootstrap(args.stack, args.incumbent, fresh=args.fresh),
        "legacy-shutdown": manager.shutdown_legacy_projects,
    }
    if name.startswith("deploy-"):
        outcome = manager.deploy_control(name.removeprefix("deploy-"), args.stack)  # type: ignore[arg-type]
    else:
        outcome = handlers[name]()
    _print_steps([outcome] if isinstance(outcome, StepResult) else outcome, out)
    return 0
