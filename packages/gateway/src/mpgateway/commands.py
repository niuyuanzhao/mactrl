"""``ucp-ctl`` / ``macctl`` subcommands owned by the gateway: feature-record syncs, wire audit, and CPA operations.

Standalone CLI (``ucp-ctl`` / ``python -m mpgateway.commands``) supports:
``--wrapper-manifest``, ``claude-features``, ``agy-features``, ``agy-gate``, ``codex-features``,
``model-context``, ``cpa``, ``cpa-session``, ``cpa-overrides``, ``cpa-sweep-leftovers``, and ``cpa-keys``.

Exit codes: 0 success or nothing to do (including a missing binary), 1 failure, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from mpcore.launchd import ServiceSpec
from mpcore.paths import brew_prefix as _core_brew_prefix
from mpcore.process import run_argv

from .cpa import (
    CPA_OVERRIDES_SERVICE,
    CPA_SETTINGS_ENV,
    CpaSettings,
    cpa_chores,
    cpa_keys,
    cpa_sync,
    install_cpa_service,
    phases as cpa_phases,
    resolve_cpa_settings,
    state_dir as cpa_state_dir,
    uninstall_cpa_service,
)
from .features import agy, claude, codex, model_context, resolve_settings_dir
from .features.record import SyncOutcome
from .manifest import wrapper_manifest

RECORDS = {
    "claude-features": "claude-code-features.json",
    "agy-features": "agy-features.json",
    "codex-features": "codex-features.json",
    "model-context": "model-context.json",
}
_SYNCS: dict[str, Callable[..., SyncOutcome]] = {
    "agy-features": agy.sync,
    "claude-features": claude.sync,
    "codex-features": codex.sync,
    "model-context": model_context.sync,
}
CPA_COMMANDS = ("cpa", "cpa-session", "cpa-overrides", "cpa-sweep-leftovers", "cpa-keys")
_TEMPLATE_RE = re.compile(r"\{([a-z0-9_]+)\}")
_PROFILE_ENV_KEYS = ("MACTRL_PROFILE", "MACCTL_PROFILE")
_SETTINGS_DIR_ENV = "MPGATEWAY_SETTINGS_DIR"


def _default_brew_prefix(env: Mapping[str, str] | None = None) -> str:
    return str(_core_brew_prefix(env=env))


def _expand_templates(value: Any, variables: Mapping[str, str]) -> Any:
    """Recursively expand ``{name}`` placeholders in YAML values."""
    from mpcore.plugin_manifest import expand_templates

    return expand_templates(value, variables, pattern=_TEMPLATE_RE)


def _anchor_path(raw: Any, base: Path) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    expanded = Path(raw).expanduser()
    return str(expanded if expanded.is_absolute() else (base / expanded).resolve())


def _build_host_lite(host_data: Any) -> Any:
    if not isinstance(host_data, Mapping):
        return None
    anchor_raw = host_data.get("anchor")
    anchor_ns = None
    if isinstance(anchor_raw, Mapping):
        app_path = str(anchor_raw.get("app_path") or "~/Applications/Platform Host.app")
        exe_name = str(anchor_raw.get("executable_name") or "platform-host")
        executable = Path(app_path).expanduser() / "Contents" / "MacOS" / exe_name
        anchor_ns = SimpleNamespace(**dict(anchor_raw), executable=executable)
    return SimpleNamespace(**{**dict(host_data), "anchor": anchor_ns})


def _load_profile_lite(profile_path: Path | str | None = None, *, env: Mapping[str, str] | None = None) -> Any:
    """Load a standalone lightweight profile from YAML using ``mpcore.plugin_manifest.load_service_profile_yaml``.

    Avoids importing ``mpcli`` so ``mpgateway`` stays strictly independent in the package DAG.
    """
    from mpcore.plugin_manifest import load_service_profile_yaml

    source = os.environ if env is None else env
    brew_env = dict(source)
    if "MACTRL_BREW_PREFIX" not in brew_env:
        brew_env["MACTRL_BREW_PREFIX"] = _default_brew_prefix(source)
    base_profile = load_service_profile_yaml(profile_path, env=brew_env)
    if base_profile is None:
        return None
    path = Path(base_profile.profile_path)
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, Mapping):
        return None

    home_str = str(Path(brew_env.get("HOME") or Path.home()))
    profile_dir_str = str(path.parent)
    local_bin_str = str(Path(home_str) / ".local" / "bin")
    brew_prefix_str = brew_env["MACTRL_BREW_PREFIX"]
    state_dir_str = str(base_profile.state_dir or "")
    cache_dir_str = str(base_profile.cache_dir or "")
    template_vars = {
        "home": home_str,
        "profile": str(path),
        "profile_dir": profile_dir_str,
        "local_bin": local_bin_str,
        "brew_prefix": brew_prefix_str,
        "state_dir": state_dir_str,
        "cache_dir": cache_dir_str,
    }
    expanded = _expand_templates(dict(loaded), template_vars)

    machine_raw = expanded.get("machine")
    machine_dict = dict(machine_raw) if isinstance(machine_raw, Mapping) else {}
    for key in ("packages_dir", "shell_dir", "host_dir", "update_lock", "cpa_settings", "claude_settings"):
        if key in machine_dict and machine_dict[key] is not None:
            machine_dict[key] = _anchor_path(machine_dict[key], path.parent)
    machine_ns = SimpleNamespace(**machine_dict)

    host_data: Any = expanded.get("host")
    if host_data is None and machine_dict.get("host_dir"):
        host_yaml = Path(machine_dict["host_dir"]) / "host.yaml"
        if host_yaml.is_file():
            try:
                parsed_host = yaml.safe_load(host_yaml.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                parsed_host = None
            if isinstance(parsed_host, Mapping):
                host_data = _expand_templates(dict(parsed_host), template_vars)
    host_ns = _build_host_lite(host_data)

    plugins_raw = expanded.get("plugins")
    plugins_list: list[dict[str, Any]] = []
    if isinstance(plugins_raw, list):
        for entry in plugins_raw:
            if not isinstance(entry, Mapping):
                continue
            item = dict(entry)
            raw_vars = item.get("vars")
            if isinstance(raw_vars, Mapping):
                vars_dict = dict(raw_vars)
                for key in ("cpa_settings", "gateway_settings_dir", "claude_settings"):
                    if key in vars_dict and vars_dict[key] is not None:
                        vars_dict[key] = _anchor_path(vars_dict[key], path.parent)
                item["vars"] = vars_dict
            plugins_list.append(item)

    containers = expanded.get("containers")
    return SimpleNamespace(
        profile_path=str(path),
        state_dir=state_dir_str or None,
        cache_dir=cache_dir_str or None,
        enabled_modules=list(base_profile.enabled_modules),
        service_modules=dict(base_profile.service_modules),
        service_retired_labels=dict(base_profile.service_retired_labels),
        services=list(base_profile.services),
        machine=machine_ns,
        host=host_ns,
        containers=containers,
        plugins=plugins_list,
    )


def _plugin_var(profile: Any, key: str) -> str | None:
    """Return the first active plugin's ``vars[key]`` string from a profile, if any."""
    plugins = getattr(profile, "plugins", None)
    if not isinstance(plugins, (list, tuple)):
        return None
    enabled_raw = getattr(profile, "enabled_modules", None)
    enabled_modules = set(enabled_raw) if isinstance(enabled_raw, (list, tuple, set, frozenset)) and enabled_raw else None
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
        if isinstance(variables, Mapping):
            val = variables.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _resolve_gateway_settings_dir(
    profile: Any = None,
    *,
    settings_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve gateway settings dir from explicit arg, env, profile/plugins[].vars, or CPA settings parent."""
    if settings_dir is not None and str(settings_dir).strip():
        return Path(str(settings_dir)).expanduser()
    source = os.environ if env is None else env
    env_dir = (source.get(_SETTINGS_DIR_ENV) or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    if profile is not None:
        plugin_dir = _plugin_var(profile, "gateway_settings_dir")
        if plugin_dir:
            return Path(plugin_dir).expanduser()
        containers = profile.get("containers") if isinstance(profile, Mapping) else getattr(profile, "containers", None)
        gateway = containers.get("gateway") if isinstance(containers, Mapping) else getattr(containers, "gateway", None)
        declared = gateway.get("settings_dir") if isinstance(gateway, Mapping) else getattr(gateway, "settings_dir", None)
        if isinstance(declared, str) and declared.strip():
            return Path(declared).expanduser()
        resolved = resolve_settings_dir(profile, env={})
        if resolved is not None:
            return resolved
    cpa_env = (source.get(CPA_SETTINGS_ENV) or "").strip()
    if cpa_env:
        parent = Path(cpa_env).expanduser().parent
        if parent.is_dir():
            return parent
    return resolve_settings_dir(profile, env=source)


def _parser(name: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"ucp-ctl {name}", description=f"Re-extract {RECORDS[name]}.")
    parser.add_argument("--check", action="store_true", help="Report only; do not write.")
    parser.add_argument("--binary", default=None, help="Binary to read (default: the installed one).")
    parser.add_argument("--file", default=None, help="Record file (default: the gateway settings directory).")
    parser.add_argument("--settings-dir", default=None, help="Gateway settings directory containing feature records.")
    if name in ("agy-features", "claude-features"):
        parser.add_argument("--skip-gate", action="store_true", help="Skip the two-sided wire audit.")
    if name == "agy-features":
        for source in ("desktop", "cli", "cpa"):
            parser.add_argument(f"--{source}", help=f"Antigravity extraction {source} binary override.")
    return parser


def _cpa_flags(settings: CpaSettings) -> list[str]:
    flags: list[str] = []
    for flag, value in (
        ("--conf", settings.cpa_conf),
        ("--auth-dir", settings.cpa_auth_dir),
        ("--declaration", settings.cpa_declaration),
        ("--status-file", settings.cpa_status),
        ("--policy", settings.cpa_policy),
        ("--management-env", settings.cpa_management_env),
    ):
        if value is not None:
            flags += [flag, str(value)]
    return flags


def _print_result(result: dict[str, Any], *, as_json: bool = False) -> int:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(result.get("exit_code", 0))
    for line in result.get("actions", []):
        print(line)
    for line in result.get("warnings", []):
        print(line, file=sys.stderr)
    if result.get("message"):
        print(result["message"], file=sys.stderr if result["status"] == "failed" else sys.stdout)
    return int(result.get("exit_code", 0))


def _service_command(profile: Any, suffix: str, action: str, *, check: bool = False) -> int:
    try:
        if action == "uninstall":
            status, message = uninstall_cpa_service(profile, suffix)
        else:
            status, message = install_cpa_service(profile, suffix, check=check)
    except LookupError as exc:
        status, message = "failed", str(exc)
    print(message, file=sys.stderr if status in ("failed", "missing") else sys.stdout)
    return {"failed": 1, "missing": 2}.get(status, 0)


def _find_session_supervisor() -> str | None:
    found = shutil.which("claude-session-supervisor")
    if found and Path(found).is_file() and os.access(found, os.X_OK):
        return found
    candidate = Path.home() / ".local" / "bin" / "claude-session-supervisor"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _run_session_respawn(binary: str) -> int:
    res = run_argv([binary, "respawn"], timeout=120)
    if res.stdout:
        sys.stdout.write(res.stdout.decode("utf-8", errors="replace"))
    if res.stderr:
        sys.stderr.write(res.stderr.decode("utf-8", errors="replace"))
    if res.timed_out:
        return 124
    return 0 if res.returncode is None else int(res.returncode)


def run_sync(
    name: str,
    argv: Sequence[str],
    *,
    profile: Any = None,
    settings_dir: Path | str | None = None,
) -> int:
    """Parse sync flags, run the named sync and print its outcome; returns the exit code."""
    if name not in RECORDS:
        print(f"unknown gateway command: {name}", file=sys.stderr)
        return 2
    try:
        args = _parser(name).parse_args(list(argv))
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    explicit_settings_dir = args.settings_dir if args.settings_dir is not None else settings_dir
    if args.file:
        path = Path(args.file)
    else:
        settings = _resolve_gateway_settings_dir(profile, settings_dir=explicit_settings_dir)
        if settings is None:
            print(f"{name}: gateway settings directory is not configured; pass --file or --settings-dir", file=sys.stderr)
            return 2
        path = settings / RECORDS[name]
        if not args.check:
            try:
                settings.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                print(f"{name}: cannot create {settings}: {exc}", file=sys.stderr)
                return 1
    sync = _SYNCS.get(name)
    if sync is None:
        print(f"{name}: extractor is not available in this build; {path.name} left untouched", file=sys.stderr)
        return 1
    overrides: dict[str, Any] = {}
    if name == "agy-features":
        overrides = {f"{source}_path": getattr(args, source) for source in ("desktop", "cli", "cpa")}
        if args.binary and overrides["desktop_path"]:
            print(f"{name}: --binary and --desktop are aliases; pass only one", file=sys.stderr)
            return 2
    outcome = sync(path, binary=args.binary, check=args.check, **overrides)
    if outcome.message:
        print(f"{name}: {outcome.message}", file=sys.stderr if not outcome.ok else sys.stdout)
    if (
        name in ("agy-features", "claude-features")
        and not args.skip_gate
        and not any((args.binary, args.file, *overrides.values()))
        and outcome.status != "skipped"
        and (outcome.ok or (name == "claude-features" and outcome.changed))
    ):
        from . import features

        if features.agy_gate_inputs(path.parent):
            from .features import agy_gate

            gate_code = agy_gate.main(["--quiet-ok"], settings_dir=path.parent)
            return outcome.exit_code or gate_code
    return outcome.exit_code


def _build_cpa_fingerprint_parser(prog: str, *, description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description=description, allow_abbrev=False)
    parser.add_argument("--conf", type=Path, default=None, help="CPA config path override.")
    parser.add_argument("--baseline", type=Path, default=None, help="Gateway client baseline JSON override.")
    parser.add_argument("--claude", default=None, help="Claude Code binary path override.")
    parser.add_argument("--brew", default=None, help="Homebrew binary path override.")
    parser.add_argument("--no-restart", action="store_true", help="Do not restart CPA after updating fingerprint.")
    parser.add_argument("--dry-run", action="store_true", help="Report without measuring or mutating CPA config.")
    parser.add_argument("--check", action="store_true", help="Alias for --dry-run.")
    return parser


def _fingerprint_passthrough_args(parsed: argparse.Namespace) -> list[str]:
    extra: list[str] = []
    if parsed.conf is not None:
        extra += ["--conf", str(parsed.conf)]
    if parsed.baseline is not None:
        extra += ["--baseline", str(parsed.baseline)]
    if parsed.claude is not None:
        extra += ["--claude", str(parsed.claude)]
    if parsed.brew is not None:
        extra += ["--brew", str(parsed.brew)]
    if parsed.no_restart:
        extra.append("--no-restart")
    return extra


def _build_cpa_overrides_parser() -> argparse.ArgumentParser:
    parser = cpa_sync.build_parser()
    parser.prog = "ucp-ctl cpa-overrides"
    parser.description = (
        "Render CPA upstream overrides and credential policy "
        "(also supports `install`, `uninstall`, and `status`)."
    )
    parser.add_argument("--dry-run", action="store_true", help="Report only; do not restart or write.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON result.")
    return parser


def _build_cpa_sweep_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ucp-ctl cpa-sweep-leftovers",
        description="Sweep CPA request-body leftover folders.",
        allow_abbrev=False,
    )
    parser.add_argument("--check", action="store_true", help="Report only; do not delete leftover folders.")
    parser.add_argument("--dry-run", action="store_true", help="Alias for --check.")
    parser.add_argument("--auth-dir", type=Path, default=None, help="CPA auth directory override.")
    parser.add_argument("--process", default=None, help="CPA process name override (used with --auth-dir).")
    return parser


def _run_cpa_command(profile: Any, name: str, argv: Sequence[str]) -> int:
    settings = resolve_cpa_settings(profile)
    args = list(argv)
    if name == "cpa":
        if args[:1] == ["fingerprint"]:
            parser = _build_cpa_fingerprint_parser(
                "ucp-ctl cpa fingerprint",
                description="Measure local Claude Code fingerprint and sync CPA header defaults.",
            )
            try:
                parsed = parser.parse_args(args[1:])
            except SystemExit as exc:
                return 0 if exc.code == 0 else 2
            dry_run = bool(parsed.dry_run or parsed.check)
            passthrough = _fingerprint_passthrough_args(parsed)
            return _print_result(cpa_phases.run_fingerprint_step(settings, dry_run=dry_run, extra_args=passthrough))
        parser = _build_cpa_fingerprint_parser(
            "ucp-ctl cpa",
            description=(
                "Run CPA OpenCode session sync, session supervisor respawn, Claude fingerprint sync, "
                "and leftover sweep (use `ucp-ctl cpa fingerprint` to run fingerprint sync alone)."
            ),
        )
        try:
            parsed = parser.parse_args(args)
        except SystemExit as exc:
            return 0 if exc.code == 0 else 2
        dry_run = bool(parsed.dry_run or parsed.check)
        passthrough = _fingerprint_passthrough_args(parsed)
        session_argv = [
            "opencode-session",
            *(["--config", str(settings.cpa_conf)] if settings.cpa_conf else []),
            *(["--check"] if dry_run else []),
        ]
        session_rc = cpa_chores.main(session_argv)
        supervisor = None if dry_run else _find_session_supervisor()
        respawn_rc = _run_session_respawn(supervisor) if supervisor else 0
        fp_rc = _print_result(cpa_phases.run_fingerprint_step(settings, dry_run=dry_run, extra_args=passthrough))
        if supervisor and respawn_rc != 0:
            respawn_rc = _run_session_respawn(supervisor)
        _print_result(cpa_phases.run_sweep_leftovers_phase(profile, dry_run=dry_run))
        return fp_rc or respawn_rc or session_rc
    if name == "cpa-session":
        try:
            return cpa_chores.main(
                ["opencode-session", *(["--config", str(settings.cpa_conf)] if settings.cpa_conf else []), *args]
            )
        except SystemExit as exc:
            return 0 if exc.code == 0 else 2
    if name == "cpa-overrides":
        if args[:1] in (["install"], ["uninstall"]):
            action = args[0]
            svc_parser = argparse.ArgumentParser(
                prog=f"ucp-ctl cpa-overrides {action}",
                description=f"{action.capitalize()} the CPA overrides LaunchAgent.",
                allow_abbrev=False,
            )
            if action == "install":
                svc_parser.add_argument("--check", action="store_true", help="Report only; do not write or load.")
                svc_parser.add_argument("--dry-run", action="store_true", help="Alias for --check.")
            try:
                parsed = svc_parser.parse_args(args[1:])
            except SystemExit as exc:
                return 0 if exc.code == 0 else 2
            check = bool(getattr(parsed, "check", False) or getattr(parsed, "dry_run", False))
            if action == "install":
                auth_dir = settings.cpa_auth_dir or (Path.home() / ".cli-proxy-api")
                if not auth_dir.is_dir():
                    print(f"no CPA account directory ({auth_dir}); skipping cpa-overrides LaunchAgent install")
                    return 0
                profile_state = getattr(profile, "state_dir", None)
                default_state = Path(str(profile_state)).expanduser() if profile_state else cpa_state_dir(os.environ)
                decl_path = settings.cpa_declaration or (default_state / "cpa" / "cpa-upstream-overrides.json")
                if not decl_path.exists():
                    if not check:
                        decl_path.parent.mkdir(parents=True, exist_ok=True)
                        decl_path.write_text('{"overrides": {}}\n', encoding="utf-8")
                    else:
                        print(f"would seed minimal CPA overrides declaration at {decl_path}")
            return _service_command(profile, CPA_OVERRIDES_SERVICE, action, check=check)
        if args[:1] not in (["-h"], ["--help"]) and (args[:1] == ["status"] or "--agent" in args):
            try:
                return cpa_sync.main([*args, *_cpa_flags(settings)])
            except SystemExit as exc:
                return 0 if exc.code == 0 else 2
        parser = _build_cpa_overrides_parser()
        try:
            parsed = parser.parse_args(args)
        except SystemExit as exc:
            return 0 if exc.code == 0 else 2
        as_json = bool(parsed.as_json)
        dry_run = bool(parsed.dry_run or parsed.check)
        passthrough = [a for a in args if a not in ("--json", "--dry-run", "--check")]
        result = cpa_phases.run_cpa_overrides_phase(profile, dry_run=dry_run, extra_args=passthrough)
        return _print_result(result, as_json=as_json)
    if name == "cpa-sweep-leftovers":
        parser = _build_cpa_sweep_parser()
        try:
            parsed = parser.parse_args(args)
        except SystemExit as exc:
            return 0 if exc.code == 0 else 2
        if parsed.check or parsed.dry_run:
            return _print_result(cpa_phases.run_sweep_leftovers_phase(profile, dry_run=True))
        if parsed.auth_dir is not None:
            sweep_argv = [
                "sweep",
                "--auth-dir",
                str(parsed.auth_dir),
                *(["--process", str(parsed.process)] if parsed.process else []),
            ]
            return cpa_chores.main(sweep_argv)
        return _print_result(cpa_phases.run_sweep_leftovers_phase(profile, dry_run=False))
    if name == "cpa-keys":
        try:
            return cpa_keys.main(args, settings=settings)
        except SystemExit as exc:
            return 0 if exc.code == 0 else 2
    print(f"unknown gateway command: {name}", file=sys.stderr)
    return 2


def macctl_command(
    profile: Any,
    name: str,
    argv: Sequence[str],
    *,
    settings_dir: Path | str | None = None,
) -> int:
    """Dispatch a gateway feature sync, wire audit, CPA command, or ``--wrapper-manifest``."""
    args = list(argv)
    if name == "--wrapper-manifest" or args[:1] == ["--wrapper-manifest"]:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    if name == "agy-gate":
        from .features import agy_gate

        resolved_dir = _resolve_gateway_settings_dir(profile, settings_dir=settings_dir)
        has_explicit_flag = any(
            a in ("-h", "--help", "--settings-dir") or a.startswith("--settings-dir=")
            for a in args
        ) or (
            any(a == "--claude-features" or a.startswith("--claude-features=") for a in args)
            and any(a == "--agy-features" or a.startswith("--agy-features=") for a in args)
        )
        if resolved_dir is None and not has_explicit_flag:
            print("agy-gate: gateway settings directory is not configured; pass --settings-dir", file=sys.stderr)
            return 2
        try:
            return agy_gate.main(args, settings_dir=resolved_dir)
        except SystemExit as exc:
            return 0 if exc.code == 0 else 2
    if name in CPA_COMMANDS:
        return _run_cpa_command(profile, name, args)
    return run_sync(name, args, profile=profile, settings_dir=settings_dir)


def _extract_global_flags(argv: Sequence[str]) -> tuple[str | None, str | None, list[str]]:
    """Extract leading global ``--profile`` and ``--settings-dir`` flags before the subcommand."""
    profile_arg: str | None = None
    settings_dir_arg: str | None = None
    args = list(argv)
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--profile":
            if idx + 1 >= len(args):
                raise ValueError("--profile requires a path argument")
            profile_arg = args[idx + 1]
            idx += 2
            continue
        if token.startswith("--profile="):
            profile_arg = token.split("=", 1)[1]
            idx += 1
            continue
        if token == "--settings-dir":
            if idx + 1 >= len(args):
                raise ValueError("--settings-dir requires a path argument")
            settings_dir_arg = args[idx + 1]
            idx += 2
            continue
        if token.startswith("--settings-dir="):
            settings_dir_arg = token.split("=", 1)[1]
            idx += 1
            continue
        break
    return profile_arg, settings_dir_arg, args[idx:]


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``ucp-ctl`` / ``python -m mpgateway.commands`` / ``python -m mpgateway.features``."""
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["--wrapper-manifest"]:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    try:
        profile_arg, settings_dir_arg, rest = _extract_global_flags(raw)
    except ValueError as exc:
        print(f"ucp-ctl: {exc}", file=sys.stderr)
        return 2
    if rest[:1] == ["--wrapper-manifest"]:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    all_cmds = ",".join((*RECORDS, "agy-gate", *CPA_COMMANDS))
    if not rest or rest[0] in ("-h", "--help"):
        print(f"usage: ucp-ctl [--profile PATH] [--settings-dir PATH] [--wrapper-manifest] {{{all_cmds}}} [flags]")
        return 0 if rest else 2
    if profile_arg is not None and not Path(profile_arg).expanduser().is_file():
        print(f"ucp-ctl: profile file not found: {profile_arg}", file=sys.stderr)
        return 2
    profile = _load_profile_lite(profile_arg)
    return macctl_command(profile, rest[0], rest[1:], settings_dir=settings_dir_arg)


if __name__ == "__main__":
    raise SystemExit(main())
