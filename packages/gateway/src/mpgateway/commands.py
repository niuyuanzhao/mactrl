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
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from yaml import YAMLError

from mpcore.plugin_manifest import load_service_profile_bundle
from mpcore.process import run_argv

from .cpa import (
    CPA_OVERRIDES_SERVICE,
    CPA_SETTINGS_ENV,
    _profile_gateway_path,
    _profile_plugin_path,
    cpa_chores,
    cpa_fingerprint,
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
_SETTINGS_DIR_ENV = "MPGATEWAY_SETTINGS_DIR"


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
        resolved = (_profile_plugin_path(profile, "gateway_settings_dir")
                    or _profile_gateway_path(profile, "settings_dir")
                    or resolve_settings_dir(profile, env={}))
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


def _parse_cpa_fingerprint_options(
    prog: str, *, description: str, argv: Sequence[str],
) -> tuple[cpa_fingerprint.FingerprintOptions | None, int]:
    parser = cpa_fingerprint.add_fingerprint_options(
        argparse.ArgumentParser(prog=prog, description=description, allow_abbrev=False),
        include_dry_run=True,
    )
    try:
        return cpa_fingerprint.fingerprint_options_from_namespace(parser.parse_args(list(argv))), 0
    except SystemExit as exc:
        return None, (0 if exc.code == 0 else 2)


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
        fp_only = args[:1] == ["fingerprint"]
        opts, rc = _parse_cpa_fingerprint_options(
            "ucp-ctl cpa fingerprint" if fp_only else "ucp-ctl cpa",
            description=(
                "Measure local Claude Code fingerprint and sync CPA header defaults."
                if fp_only else
                "Run CPA OpenCode session sync, session supervisor respawn, Claude fingerprint sync, "
                "and leftover sweep (use `ucp-ctl cpa fingerprint` to run fingerprint sync alone)."
            ),
            argv=args[1:] if fp_only else args,
        )
        if opts is None:
            return rc
        if fp_only:
            return _print_result(cpa_phases.run_fingerprint_step(settings, dry_run=opts.dry_run, extra_args=opts))
        session_argv = [
            "opencode-session",
            *(["--config", str(settings.cpa_conf)] if settings.cpa_conf else []),
            *(["--check"] if opts.dry_run else []),
        ]
        session_rc = cpa_chores.main(session_argv)
        supervisor = None if opts.dry_run else _find_session_supervisor()
        respawn_rc = _run_session_respawn(supervisor) if supervisor else 0
        fp_rc = _print_result(cpa_phases.run_fingerprint_step(settings, dry_run=opts.dry_run, extra_args=opts))
        if supervisor and respawn_rc != 0:
            respawn_rc = _run_session_respawn(supervisor)
        _print_result(cpa_phases.run_sweep_leftovers_phase(profile, dry_run=opts.dry_run))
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
                return cpa_sync.main([*args, *cpa_phases.cpa_sync_flags(settings)])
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
    try:
        profile_arg, settings_dir_arg, rest = _extract_global_flags(raw)
    except ValueError as exc:
        print(f"ucp-ctl: {exc}", file=sys.stderr)
        return 2
    all_cmds = ",".join((*RECORDS, "agy-gate", *CPA_COMMANDS))
    if not rest or rest[0] in ("-h", "--help"):
        print(f"usage: ucp-ctl [--profile PATH] [--settings-dir PATH] [--wrapper-manifest] {{{all_cmds}}} [flags]")
        return 0 if rest else 2
    name, *args = rest
    if name == "--wrapper-manifest" or args[:1] == ["--wrapper-manifest"]:
        return macctl_command(None, name, args)
    try:
        profile = load_service_profile_bundle(profile_arg, strict=profile_arg is not None)
    except FileNotFoundError:
        print(f"ucp-ctl: profile file not found: {profile_arg}", file=sys.stderr)
        return 2
    except (OSError, ValueError, YAMLError):
        print("ucp-ctl: cannot load service profile", file=sys.stderr)
        return 2
    return macctl_command(profile, name, args, settings_dir=settings_dir_arg)


if __name__ == "__main__":
    raise SystemExit(main())
