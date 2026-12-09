"""mactrl ``rime`` and its aliases ``input-method``, ``context-pinyin``, ``squirrel``.

Plug-in entry ``macctl_command(profile, name, argv) -> int`` with the legacy
``update.sh rime ...`` / ``context-pinyinctl.sh <command> [--dry-run] [--root PATH]`` grammar:
no arguments run ``update``; ``help``, ``-h`` and ``--help`` print the usage; an unknown
command or option exits 2; ``--root`` without a path exits 1. ``--json`` prints the result.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
import sys
import time
from typing import Any, TextIO

import httpx

from mpcore.http_guard import ResolverFn
from mpcore.plugin_manifest import build_wrapper_manifest
from mpcore.process import run_argv
from mpcore.resource import ResourceError

from . import rime_phase
from .rime_config import reroot_settings
from .rime_deploy import Runner, SignalFn
from .rime_helper import Spawn, spawn_detached

NAMES = ("rime", "input-method", "context-pinyin", "squirrel")
HELP_WORDS = ("help", "-h", "--help")
LOG_LINES_ENV = "RIME_CONTEXT_RERANK_LOG_LINES"
USAGE = """\
Usage: mactrl {name} [<command>] [--dry-run] [--root PATH] [--json]

Commands (default: update):
  doctor             Check Squirrel.app, xcrun and invariants (these fail doctor); warn about
                     Squirrel not running, a missing grammar, AX probe or rime_deployer
  bootstrap          Ensure librime/squirrel-app, then check the helper interpreter, compose the
                     source tree if absent, fetch grammar, build the AX probe, deploy Rime config
                     and install the LaunchAgent; stops at the first failure
  update             Ensure prerequisites, update assets, check the helper, fetch grammar, build
                     the AX probe, smoke, deploy, housekeep, then reload the LaunchAgent when its
                     definition, code or load state changed
  ensure-prereqs     Install the declared formulae and casks via `mactrl install` when missing
  update-rime-ice    Update the rime-ice framework archive, then overlay the dictionary tables
                     (alias: update-assets)
  update-dicts       Re-apply the dictionary overlay only (remove the dictionaries block from the
                     Rime settings to keep rime-ice's own tables)
  update-grammar     Download the octagram grammar into the Rime directory
  sync               Deploy the composed Rime tree into the Rime directory
  smoke              Invariants, helper doctor, backend checks, optional rime_deployer build
  housekeep          Clear staging scratch (runs at the end of every update)
  build-ax-probe     Compile the Accessibility context probe when missing or stale
  start|stop|restart|status|logs
                     Control the resident rerank helper. With the LaunchAgent installed: stop
                     unloads the job (bootout); start loads it (bootstrap) or kickstarts a loaded
                     one; restart restarts a loaded job (SIGHUP to its anchor, else kickstart) or
                     loads an unloaded one; status prints launchctl's view. Without it, these
                     manage a background helper recorded in helper.pid. logs tails helper.log
                     ($RIME_CONTEXT_RERANK_LOG_LINES lines, default from the settings).
  install-agent      Install and (re)load the per-user LaunchAgent, retiring older helper labels
                     (bootstrap and update do this when needed; run it to repair the agent)
  uninstall-agent    Unload and remove the per-user LaunchAgent
  rollback           Swap the Rime build with build.previous when present
  check-squirrel-patch
                     Clone upstream Squirrel into scratch ($SQUIRREL_PATCH_WORKDIR, which must
                     be absent or empty) and apply the surrounding-text patch; no build
  cutover-runbook    Print the steps that retire older helper agents before this one loads

Options:
  --dry-run          Report the actions without performing them
  --config PATH      Use a standalone Rime settings file (YAML/TOML/JSON)
  --root PATH        Use PATH/Rime, PATH/cache, PATH/staging, PATH/vendor and
                     PATH/rime-context-rerank instead of the declared roots
  --json             Print the result as JSON
  --wrapper-manifest Print the standalone wrapper manifest JSON and exit
"""


class UsageError(ValueError):
    """Bad command line; ``code`` is the legacy exit status (2, or 1 for ``--root`` without a path)."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RimeInvocation:
    """A parsed command line; ``command`` is ``help`` for the usage text."""

    command: str = "update"
    dry_run: bool = False
    root: str | None = None
    config: str | None = None
    json_output: bool = False
    wrapper_manifest: bool = False


def parse_argv(argv: Sequence[str]) -> RimeInvocation:
    """Parse ``[<command>] [--dry-run] [--config PATH] [--root PATH | --root=PATH] [--json] [--wrapper-manifest]``."""
    command: str | None = None
    dry_run = json_output = emit_manifest = False
    root: str | None = None
    config: str | None = None
    tokens = list(argv)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == "--dry-run":
            dry_run = True
        elif token == "--json":
            json_output = True
        elif token == "--wrapper-manifest":
            emit_manifest = True
        elif token == "--root" or token.startswith("--root="):
            value = token.partition("=")[2] if "=" in token else (tokens[index] if index < len(tokens) else "")
            index += 0 if "=" in token else 1
            if not value:
                raise UsageError("missing path after --root", code=1)
            root = value
        elif token == "--config" or token.startswith("--config="):
            value = token.partition("=")[2] if "=" in token else (tokens[index] if index < len(tokens) else "")
            index += 0 if "=" in token else 1
            if not value:
                raise UsageError("missing path after --config", code=1)
            config = value
        elif token in HELP_WORDS and command is None:
            command = "help"
        elif token.startswith("-") or command is not None:
            raise UsageError(f"unknown option: {token}")
        else:
            command = token
    if emit_manifest:
        return RimeInvocation(command="wrapper-manifest", wrapper_manifest=True)
    command = command or "update"
    if command != "help" and command not in rime_phase.COMMANDS:
        raise UsageError(f"unknown command: {command}")
    return RimeInvocation(command=command, dry_run=dry_run, root=root, config=config, json_output=json_output)


_MANIFEST_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["librime", "opencc"],
    "brew_casks": ["squirrel-app"],
    "python": ["rime-context-rerank>=0.1.0"],
}

_MANIFEST_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "rime",
        "entrypoint": "rime_rerank.rime:run_phase",
        "kind": "step",
        "title": "Squirrel and Rime assets",
        "description": "Squirrel and Rime assets and rerank helper",
        "argv": ["rime-rerank", "update", "--config", "{rime_config}"],
        "when_installed": "rime-rerank",
        "after": ["host", "python", "codeserver"],
        "before": ["services", "restart-stale"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
)

_MANIFEST_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    name: {
        "argv": ["rime-rerank", "--config", "{rime_config}"],
        "when_installed": "rime-rerank",
        "description": "Squirrel/Rime input-method asset pipeline and context-rerank helper",
    }
    for name in NAMES
}

_MANIFEST_LAUNCH_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "label": "org.macos-platform.rime-rerank",
        "domain": "gui",
        "module": "rime_rerank.rime_daemon",
    },
)


_MANIFEST_SPEC: dict[str, Any] = {
    "name": "rime",
    "package": "rime_rerank.rime",
    "description": "Squirrel/Rime input-method asset pipeline, overlay deployer, and context-rerank helper daemon.",
    "binary": "rime-ctl",
    "module": "rime_rerank.rime_commands",
    "phases": _MANIFEST_PHASES,
    "wrapper_commands": _MANIFEST_WRAPPER_COMMANDS,
    "requires": _MANIFEST_REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return Rime Context-Rerank's declarative standalone wrapper manifest (pure data, no I/O)."""
    cli_commands = (
        {
            "name": "rime",
            "aliases": list(NAMES[1:]),
            "entrypoint": "rime_rerank.rime_commands:main",
            "usage": "rime [<command>] [--config PATH] [--dry-run] [--root PATH] [--json] [--wrapper-manifest]",
        },
    )
    return build_wrapper_manifest(
        **_MANIFEST_SPEC,
        cli_commands=cli_commands,
        extra={"launch_agents": [dict(agent) for agent in _MANIFEST_LAUNCH_AGENTS]},
    )


def _log_lines(environ: Mapping[str, str]) -> int | None:
    raw = environ.get(LOG_LINES_ENV)
    if raw is None or raw == "":
        return None
    if not raw.isdigit() or int(raw) <= 0:
        raise UsageError(f"{LOG_LINES_ENV} must be a positive integer, got {raw!r}")
    return int(raw)


def render(result: Mapping[str, Any], failures: Sequence[str], *, dry_run: bool, json_output: bool, out: TextIO,
           err: TextIO) -> None:
    """Print a result: actions on stdout, warnings and one ``ERROR:`` line per failure on stderr (or JSON)."""
    if json_output:
        print(json.dumps(dict(result), ensure_ascii=False), file=out)
        return
    for action in result.get("actions", ()):
        print(f"would {action}" if dry_run else action, file=out)
    for warning in result.get("warnings", ()):
        print(f"warning: {warning}", file=err)
    for failure in failures:
        print(f"ERROR: {failure}", file=err)


def macctl_command(
    profile: Any, name: str, argv: Sequence[str], *, runner: Runner | None = None,
    installer: rime_phase.Installer | None = None, brew: Callable[[], str | None] = rime_phase.default_brew,
    signal_fn: SignalFn = os.kill, sleep: Callable[[float], None] = time.sleep, spawn: Spawn = spawn_detached,
    transport: httpx.BaseTransport | None = None, resolver: ResolverFn | None = None, uid: int | None = None,
    environ: Mapping[str, str] | None = None, out: TextIO | None = None, err: TextIO | None = None,
) -> int:
    """Run one legacy Rime command for ``profile`` and return its exit status."""
    out, err = out or sys.stdout, err or sys.stderr
    environ = os.environ if environ is None else environ
    if name not in NAMES:
        print(f"unknown Rime command group: {name}", file=err)
        return 2
    try:
        invocation = parse_argv(argv)
        log_lines = _log_lines(environ) if invocation.command == "logs" else None
    except UsageError as exc:
        print(str(exc), file=err)
        if exc.code == 2:
            print(f"Run: mactrl {name} help", file=err)
        return exc.code
    if invocation.wrapper_manifest:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2), file=out)
        return 0
    if invocation.command == "help":
        print(USAGE.format(name=name), file=out, end="")
        return 0
    try:
        settings = rime_phase.resolve_settings(profile, invocation.config)
        if invocation.root is not None:
            settings = reroot_settings(settings, invocation.root)
    except (ResourceError, ValueError) as exc:
        print(f"ERROR: {exc}", file=err)
        return 1
    resolved_brew = brew()
    exec_runner = runner or run_argv
    log = rime_phase.run_rime_command(
        invocation.command, settings, dry_run=invocation.dry_run, runner=exec_runner,
        transport=transport, resolver=resolver, signal_fn=signal_fn, sleep=sleep,
        installer=(installer if installer is not None
                   else rime_phase.profile_installer(profile, exec_runner, brew=resolved_brew)),
        brew=resolved_brew, spawn=spawn, uid=uid, environ=environ, log_lines=log_lines,
    )
    result = rime_phase.phase_result(log, dry_run=invocation.dry_run)
    # Read-only commands run for real under --dry-run, so their output is not a plan.
    would = invocation.dry_run and (invocation.command not in rime_phase.READ_ONLY_COMMANDS
                                    or invocation.command == "status")
    render(result, log.failures, dry_run=would, json_output=invocation.json_output, out=out, err=err)
    return int(result["exit_code"])


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    installer: rime_phase.Installer | None = None,
    brew: Callable[[], str | None] = rime_phase.default_brew,
    signal_fn: SignalFn = os.kill,
    sleep: Callable[[float], None] = time.sleep,
    spawn: Spawn = spawn_detached,
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
    uid: int | None = None,
    environ: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Standalone CLI entry point: ``python -m rime_rerank.rime_commands [--config PATH] [<command>] [...]``."""
    return macctl_command(
        None,
        "rime",
        sys.argv[1:] if argv is None else argv,
        runner=runner,
        installer=installer,
        brew=brew,
        signal_fn=signal_fn,
        sleep=sleep,
        spawn=spawn,
        transport=transport,
        resolver=resolver,
        uid=uid,
        environ=environ,
        out=out,
        err=err,
    )


if __name__ == "__main__":
    raise SystemExit(main())
