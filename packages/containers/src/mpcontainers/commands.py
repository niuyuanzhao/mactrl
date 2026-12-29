"""Container command parsing and dispatch for `mactrl-docker`."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from .lifecycle import ContainerManager, StepResult

COMMANDS = ("list", "doctor", "sync", "config", "install", "build", "pull", "up", "down", "logs", "ps", "locks",
            "unlock", "cleanup", "upgrade", "up-service", "sync-secrets", "frontdoor-recover", "bootstrap",
            "deploy-status", "deploy-continue", "deploy-cancel", "deploy-rollback")
ExecFn = Callable[[str, list[str], dict[str, str]], object]


def _wants_help(argv: Sequence[str]) -> bool:
    for token in argv:
        if token == "--":
            return False
        if token in ("-h", "--help"):
            return True
    return False


def _parser(name: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"mactrl-docker {name}",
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
        parser.add_argument("--light", action="store_true",
                            help="Limit unused-resource pruning to dangling images and old build cache.")
        parser.add_argument("--if-running", action="store_true",
                            help="Skip successfully if Docker is not already running.")
        parser.add_argument("--update-lock", type=Path, help="Hold this machine update lock or skip if it is busy.")
    return parser


def _print_steps(steps: Sequence[StepResult], out: TextIO) -> None:
    for step in steps:
        out.write(f"[{step.status}] {step.name}{': ' + step.detail if step.detail else ''}\n")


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
    handlers: dict[str, Callable[[], list[StepResult] | StepResult]] = {
        "sync": manager.sync,
        "config": manager.sync_config,
        "install": manager.ensure_cli,
        "build": lambda: manager.build(args.stacks),
        "pull": lambda: manager.pull(args.stacks),
        "up": lambda: manager.up(args.stacks),
        "down": lambda: manager.down(args.stacks),
        "unlock": lambda: manager.unlock(args.stacks),
        "cleanup": lambda: manager.cleanup("light" if args.light else "deep", if_running=args.if_running,
                                           update_lock=args.update_lock),
        "up-service": lambda: manager.up_service(args.stack, args.service),
        "sync-secrets": lambda: manager.project_secrets(args.stack),
        "frontdoor-recover": manager.frontdoor_recover,
        "bootstrap": lambda: manager.bootstrap(args.stack, args.incumbent, fresh=args.fresh),
    }
    if name.startswith("deploy-"):
        outcome = manager.deploy_control(name.removeprefix("deploy-"), args.stack)  # type: ignore[arg-type]
    else:
        outcome = handlers[name]()
    _print_steps([outcome] if isinstance(outcome, StepResult) else outcome, out)
    return 0
