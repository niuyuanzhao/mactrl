"""Standalone ``mactrl-docker`` CLI entrypoint for ``mpcontainers`` (no ``PlatformProfile`` required).

Supports:
  - ``mactrl-docker --wrapper-manifest`` (schema_version=1 JSON plugin manifest)
  - ``mactrl-docker --config <stacks.yaml> upgrade [--dry-run] [--json] [stacks...]``
  - ``mactrl-docker --config <stacks.yaml> sync [--dry-run] [--json] [stacks...]``
  - ``mactrl-docker --config <stacks.yaml> inventory [--json]``
  - ``mactrl-docker --config <stacks.yaml> completions [subcommands|stacks]``
  - ``mactrl-docker --config <stacks.yaml> <subcommand> [args...]`` for all container commands
    (``up``, ``down``, ``upgrade``, ``cleanup``, ``build``, ``pull``, ``ps``, ``logs``,
    ``doctor``, ``list``, ``locks``, ``unlock``, ``config``, ``install``, ``up-service``,
    ``sync-secrets``, ``frontdoor-recover``, ``bootstrap``, ``deploy-*``).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import math
import os
from pathlib import Path
import sys
from typing import Any, TextIO

from mpcore.paths import default_cache_dir_str, default_state_dir_str
from mpcore.resource import ManifestError, ResourceSpec, SnapshotLoader

from .commands import COMMANDS, ExecFn, _dispatch, _parser, _print_steps, _wants_help
from .gemini_web_login import DEFAULT_TIMEOUT_S, failure_event, run_login
from .lifecycle import ContainerManager, Ports
from .manifest import wrapper_manifest
from .phases import list_inventory, run_docker_phase, run_docker_sync
from .settings import (
    MODULE_NAME, ContainersSettings, ProfileView, load_profile_view, module_enabled, resolve_profile,
)

_EXTRA_COMMANDS = ("inventory", "completions", "uninstall", "gemini-web")
_CODECS = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}
_DEFAULT_STATE_DIR = default_state_dir_str()
_DEFAULT_CACHE_DIR = default_cache_dir_str()
CONFIG_ENV = "MACTRL_DOCKER_CONFIG"
LEGACY_CONFIG_ENV = "DOCKTEND_CONFIG"


ENABLED_MODULES_ENV = "MACTRL_ENABLED_MODULES"


def _parse_enabled_modules_env(environ: Mapping[str, str] | None = None) -> list[str] | None:
    source = os.environ if environ is None else environ
    raw = source.get(ENABLED_MODULES_ENV)
    if raw is None:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()]


def load_config_view(path: Path, *, environ: Mapping[str, str] | None = None) -> ProfileView:
    """Load either a standalone ``stacks.yaml`` (``ContainersSettings``) or a full profile mapping.

    A standalone config file contains ``ContainersSettings`` fields directly (optionally plus
    ``state_dir`` / ``cache_dir`` / ``enabled_modules``). A profile-style file contains a nested
    ``containers:`` mapping (loaded via ``load_profile_view``).

    When ``MACTRL_ENABLED_MODULES`` is set in the environment, it drives the effective
    ``enabled_modules`` list (D-17). When neither ``MACTRL_ENABLED_MODULES`` nor
    ``stacks.yaml`` specifies ``enabled_modules``, all modules declared on stacks/images
    plus ``containers`` are enabled by default for direct standalone CLI usage.
    """
    target = Path(path).expanduser()
    codec = _CODECS.get(target.suffix.lower())
    if codec is None:
        raise ManifestError("Expected a .yaml, .yml, .json, or .toml configuration file.")
    raw = SnapshotLoader(ResourceSpec(path=target, codec=codec, schema=None)).load().value
    if not isinstance(raw, dict):
        raise ManifestError(f"Configuration file {target} must contain a mapping.")
    env_modules = _parse_enabled_modules_env(environ)
    if "containers" in raw:
        view = load_profile_view(target)
        if env_modules:
            return view.model_copy(update={"enabled_modules": env_modules})
        return view
    data = dict(raw)
    state_dir = str(data.pop("state_dir", _DEFAULT_STATE_DIR))
    cache_dir = str(data.pop("cache_dir", _DEFAULT_CACHE_DIR))
    config_dir = str(data.pop("config_dir", target.resolve().parent))
    raw_enabled = data.pop("enabled_modules", None)
    settings = ContainersSettings.model_validate(data)
    if env_modules is not None:
        enabled_modules = env_modules
    elif raw_enabled is not None:
        enabled_modules = list(raw_enabled)
        if MODULE_NAME not in enabled_modules:
            enabled_modules.append(MODULE_NAME)
    else:
        enabled_modules = [MODULE_NAME]
        for stack_cfg in settings.stacks.values():
            if stack_cfg.module and stack_cfg.module not in enabled_modules:
                enabled_modules.append(stack_cfg.module)
        for img_cfg in settings.images.values():
            if img_cfg.module and img_cfg.module not in enabled_modules:
                enabled_modules.append(img_cfg.module)
    return ProfileView(
        state_dir=state_dir,
        cache_dir=cache_dir,
        enabled_modules=enabled_modules,
        containers=settings,
        config_dir=config_dir,
    )


def _split_global_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """Strictly scan leading global flags before the subcommand; never consume flags after a command."""
    help_flag = False
    manifest_flag = False
    config: str | None = None
    words = list(argv)
    idx = 0
    while idx < len(words):
        token = words[idx]
        if token in ("-h", "--help"):
            help_flag = True
            idx += 1
            continue
        if token == "--wrapper-manifest":
            manifest_flag = True
            idx += 1
            continue
        if token in ("--config", "-c"):
            if idx + 1 >= len(words):
                raise ValueError(f"{token} requires a path argument.")
            config = words[idx + 1]
            idx += 2
            continue
        if token.startswith("--config="):
            value = token.split("=", 1)[1]
            if not value:
                raise ValueError("--config requires a non-empty path argument.")
            config = value
            idx += 1
            continue
        break
    return argparse.Namespace(help=help_flag, wrapper_manifest=manifest_flag, config=config), words[idx:]


def _subcommand_parser(cmd: str) -> argparse.ArgumentParser | None:
    if cmd == "inventory":
        parser = argparse.ArgumentParser(
            prog="mactrl-docker inventory",
            description="Report declared stacks, images, runtime tools, and missing resources.",
            exit_on_error=False,
            allow_abbrev=False,
        )
        parser.add_argument("--json", action="store_true", dest="json_output")
        return parser
    if cmd == "sync":
        parser = argparse.ArgumentParser(
            prog="mactrl-docker sync",
            description="Sync runtime config, data directories, and projections without starting containers.",
            exit_on_error=False,
            allow_abbrev=False,
        )
        parser.add_argument("--dry-run", action="store_true", dest="dry_run")
        parser.add_argument("--json", action="store_true", dest="json_output")
        parser.add_argument("stacks", nargs="*")
        return parser
    if cmd == "upgrade":
        parser = argparse.ArgumentParser(
            prog="mactrl-docker upgrade",
            description="Run the full container upgrade phase.",
            exit_on_error=False,
            allow_abbrev=False,
        )
        parser.add_argument("--dry-run", action="store_true", dest="dry_run")
        parser.add_argument("--json", action="store_true", dest="json_output")
        parser.add_argument("stacks", nargs="*")
        return parser
    if cmd == "completions":
        parser = argparse.ArgumentParser(
            prog="mactrl-docker completions",
            description="Emit shell completion candidates for subcommands or stacks.",
            exit_on_error=False,
            allow_abbrev=False,
        )
        parser.add_argument("kind", nargs="?", choices=("subcommands", "stacks"), default="subcommands")
        return parser
    if cmd == "uninstall":
        parser = argparse.ArgumentParser(
            prog="mactrl-docker uninstall",
            description="Stop all managed container stacks cleanly when disabling mactrl-docker.",
            exit_on_error=False,
            allow_abbrev=False,
        )
        parser.add_argument("--dry-run", action="store_true", dest="dry_run")
        parser.add_argument("--json", action="store_true", dest="json_output")
        return parser
    if cmd == "gemini-web":
        parser = argparse.ArgumentParser(
            prog="mactrl-docker gemini-web", description="Renew a Gemini Web account in disposable Camoufox.",
            exit_on_error=False, allow_abbrev=False,
        )
        parser.add_argument("operation", choices=("login",))
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--timeout-s", type=float, help="Login deadline in seconds (default: 1200).")
        modes.add_argument("--cancel", dest="action", action="store_const", const="cancel",
                           help="Remove an abandoned helper and its data; does not signal another CLI.")
        modes.add_argument("--status", dest="action", action="store_const", const="status",
                           help="Report whether the helper is running or has leftovers.")
        return parser
    if cmd in COMMANDS:
        return _parser(cmd, prog_prefix="mactrl-docker")
    return None


def _usage_text() -> str:
    all_cmds = ", ".join((*COMMANDS, *_EXTRA_COMMANDS))
    return (
        "usage: mactrl-docker [--wrapper-manifest] [--config PATH] <command> [args...]\n\n"
        f"Commands: {all_cmds}\n"
    )


def _phase_json(result: Any) -> dict[str, Any]:
    actions = [
        " ".join(part for part in (step.name, step.status, step.detail) if part)
        for step in result.steps
    ]
    return {
        "name": "docker",
        "status": result.status,
        "ok": result.ok,
        "dry_run": result.dry_run,
        "message": result.error or "",
        "actions": actions,
        "steps": [step.model_dump(mode="json") for step in result.steps],
        "exit_code": 0 if result.ok else 1,
    }


def _resolve_config_path(explicit: str | None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser()
    for env_key in (CONFIG_ENV, LEGACY_CONFIG_ENV, "MACTRL_PROFILE", "MACCTL_PROFILE"):
        env_val = os.environ.get(env_key)
        if env_val:
            return Path(env_val).expanduser()
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    ports: Ports | None = None,
    home: Path | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    exec_fn: ExecFn = os.execvpe,
) -> int:
    """Standalone ``mactrl-docker`` CLI entrypoint; returns 0 on success, 1 on failure, 2 on usage error."""
    out = out or sys.stdout
    err = err or sys.stderr
    words = list(sys.argv[1:] if argv is None else argv)
    try:
        known, rest = _split_global_args(words)
    except ValueError as exc:
        err.write(f"mactrl-docker: {exc}\n")
        return 2

    if known.wrapper_manifest:
        out.write(json.dumps(wrapper_manifest(), indent=2) + "\n")
        return 0
    if known.help:
        out.write(_usage_text())
        return 0
    if not rest:
        err.write(_usage_text())
        return 2

    cmd, cmd_args = rest[0], rest[1:]
    parser = _subcommand_parser(cmd)
    if parser is None:
        err.write(
            f"Unknown mactrl-docker command: {cmd}. Commands: {', '.join((*COMMANDS, *_EXTRA_COMMANDS))}.\n"
        )
        return 2
    if _wants_help(cmd_args):
        parser.print_help(out)
        return 0
    if cmd == "completions":
        return _handle_completions(cmd_args, known.config, out=out, err=err, ports=ports, home=home)

    config_path = _resolve_config_path(known.config)
    if config_path is None:
        err.write(f"mactrl-docker: pass --config <stacks.yaml> or set {CONFIG_ENV}.\n")
        return 2
    try:
        view = load_config_view(config_path, environ=None if ports is None else ports.environ)
    except (ManifestError, OSError, ValueError) as exc:
        err.write(f"mactrl-docker: cannot load config {config_path}: {exc}\n")
        return 2

    try:
        parsed = parser.parse_args(cmd_args)
    except (argparse.ArgumentError, SystemExit) as exc:
        if isinstance(exc, SystemExit) and exc.code == 0:
            return 0
        err.write(f"mactrl-docker {cmd}: {exc}\n")
        return 2

    if cmd == "inventory":
        data = list_inventory(view, ports=ports, home=home)
        if parsed.json_output:
            out.write(json.dumps(data) + "\n")
        else:
            out.write(json.dumps(data, indent=2) + "\n")
        return 0

    if cmd == "sync":
        if not module_enabled(view):
            payload = {"name": "docker", "status": "skipped", "ok": True, "message": "Containers module disabled."}
            out.write((json.dumps(payload) if parsed.json_output else "[skipped] containers: disabled") + "\n")
            return 0
        result = run_docker_sync(
            view, dry_run=parsed.dry_run, ports=ports, home=home, stacks=parsed.stacks,
        )
        if parsed.json_output:
            out.write(json.dumps(_phase_json(result)) + "\n")
        else:
            _print_steps(result.steps, out)
        return 0 if result.ok else 1

    if cmd == "upgrade":
        if not module_enabled(view):
            payload = {"name": "docker", "status": "skipped", "ok": True, "message": "Containers module disabled."}
            out.write((json.dumps(payload) if parsed.json_output else "[skipped] containers: disabled") + "\n")
            return 0
        result = run_docker_phase(
            view, dry_run=parsed.dry_run, ports=ports, home=home, stacks=parsed.stacks,
        )
        if parsed.json_output:
            out.write(json.dumps(_phase_json(result)) + "\n")
        else:
            _print_steps(result.steps, out)
        return 0 if result.ok else 1

    if cmd == "uninstall":
        resolved = resolve_profile(view, home=home, environ=None if ports is None else ports.environ)
        try:
            with ContainerManager(resolved, ports, dry_run=parsed.dry_run) as manager:
                steps = manager.uninstall()
        except (RuntimeError, OSError, ValueError) as exc:
            err.write(f"mactrl-docker uninstall: {exc}\n")
            return 1
        if parsed.json_output:
            payload = {
                "name": "docker",
                "action": "uninstall",
                "ok": True,
                "dry_run": parsed.dry_run,
                "steps": [step.model_dump(mode="json") for step in steps],
            }
            out.write(json.dumps(payload) + "\n")
        else:
            _print_steps(steps, out)
        return 0

    if cmd == "gemini-web":
        timeout = DEFAULT_TIMEOUT_S if parsed.timeout_s is None else parsed.timeout_s
        if not 0 < timeout < math.inf:
            err.write("mactrl-docker gemini-web: --timeout-s must be positive and finite.\n")
            return 2
        return _gemini_web(view, parsed.action or "login", timeout, out, ports=ports, home=home)

    if not module_enabled(view):
        err.write("The containers module is not enabled in this configuration.\n")
        return 1

    resolved = resolve_profile(view, home=home, environ=None if ports is None else ports.environ)
    try:
        with ContainerManager(resolved, ports) as manager:
            return _dispatch(manager, cmd, parsed, out, exec_fn)
    except (RuntimeError, OSError, ValueError) as exc:
        err.write(f"mactrl-docker {cmd}: {exc}\n")
        return 1


def _gemini_web(view: ProfileView, action: str, timeout: float, out: TextIO, *,
                ports: Ports | None, home: Path | None) -> int:
    try:
        if not module_enabled(view):
            raise ValueError
        resolved = resolve_profile(view, home=home, environ=None if ports is None else ports.environ)
        with ContainerManager(resolved, ports) as manager:
            return run_login(manager, action, timeout, out)
    except (OSError, RuntimeError, ValueError):
        print(json.dumps(failure_event("config_error", action), ensure_ascii=False), file=out, flush=True)
        return 1


def _handle_completions(
    cmd_args: Sequence[str],
    config: str | None,
    *,
    out: TextIO,
    err: TextIO,
    ports: Ports | None,
    home: Path | None,
) -> int:
    if len(cmd_args) > 1:
        err.write("mactrl-docker completions: expected at most one argument ('subcommands' or 'stacks').\n")
        return 2
    kind = cmd_args[0] if cmd_args else "subcommands"
    if kind == "subcommands":
        for name in (*COMMANDS, *_EXTRA_COMMANDS):
            out.write(name + "\n")
        return 0
    if kind == "stacks":
        config_path = _resolve_config_path(config)
        if config_path is None:
            return 0
        try:
            view = load_config_view(config_path, environ=None if ports is None else ports.environ)
            resolved = resolve_profile(view, home=home, environ=None if ports is None else ports.environ)
        except (ManifestError, OSError, ValueError):
            return 0
        for stack in sorted(resolved.stacks, key=lambda item: item.name):
            out.write(stack.name + "\n")
        return 0
    err.write(f"Unknown completion kind: {kind!r}; expected 'subcommands' or 'stacks'.\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
