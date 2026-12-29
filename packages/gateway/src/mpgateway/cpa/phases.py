"""Gateway-owned CPA phases: overrides, overrides LaunchAgent, OpenCode session, fingerprint, leftover sweep."""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mpcore.plugin_manifest import phase_result_dict

from . import (
    CPA_OVERRIDES_SERVICE,
    CpaSettings,
    cpa_chores,
    cpa_fingerprint,
    cpa_sync,
    install_cpa_service,
    resolve_cpa_settings,
    state_dir,
)

Result = dict[str, Any]


def _result(status: str, message: str = "", *, actions: Sequence[str] = (), warnings: Sequence[str] = (), exit_code: int | None = None) -> Result:
    return phase_result_dict(None, status, message=message, actions=actions, warnings=warnings, exit_code=exit_code)


_CPA_SYNC_PATH_FLAGS: tuple[tuple[str, str], ...] = (
    ("--conf", "cpa_conf"), ("--auth-dir", "cpa_auth_dir"), ("--declaration", "cpa_declaration"),
    ("--status-file", "cpa_status"), ("--policy", "cpa_policy"), ("--management-env", "cpa_management_env"),
)


def cpa_sync_flags(settings: CpaSettings) -> list[str]:
    """Serialize non-None CPA settings into ``cpa_sync`` CLI flags from one canonical table."""
    flags = [tok for flag, attr in _CPA_SYNC_PATH_FLAGS
             if (val := getattr(settings, attr)) is not None for tok in (flag, str(val))]
    if settings.cpa_logs_max_total_size_mb is not None:
        flags.extend(("--logs-max-total-size-mb", str(settings.cpa_logs_max_total_size_mb)))
    return flags


def cpa_sync_args(settings: CpaSettings, *extra: str) -> Any:
    """Build a parsed ``cpa_sync`` namespace combining ``extra`` flags with ``settings`` defaults."""
    return cpa_sync.build_parser().parse_args([*extra, *cpa_sync_flags(settings)])


_cpa_sync_args = cpa_sync_args


def run_cpa_overrides_agent_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> Result:
    """Install the declared cpa-overrides LaunchAgent (skipped when CPA has no account directory)."""
    auth_dir = resolve_cpa_settings(profile).cpa_auth_dir or Path.home() / ".cli-proxy-api"
    if not auth_dir.is_dir():
        return _result("skipped", f"no CPA account directory ({auth_dir}); the overrides agent is not needed")
    try:
        status, message = install_cpa_service(profile, CPA_OVERRIDES_SERVICE, check=dry_run, runner=runner)
    except LookupError as exc:
        return _result("failed", str(exc))
    if status == "missing":
        return _result("failed", message + "; add its ServiceSpec to the profile")
    return _result(status, "" if status == "ok" else message, actions=[] if status == "ok" else [message])


def run_cpa_overrides_phase(
    profile: Any,
    *,
    dry_run: bool,
    runner: Any = None,
    extra_args: Sequence[str] = (),
) -> Result:
    """Restart CPA after a formula upgrade, then render upstream overrides and credential policy."""
    del runner
    settings = resolve_cpa_settings(profile)
    lines: list[tuple[str, bool]] = []
    actions: list[str] = []
    sync_extra = [*extra_args, *(["--check"] if dry_run and "--check" not in extra_args else [])]
    try:
        parsed = _cpa_sync_args(settings, *sync_extra)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return _result("failed", f"invalid cpa-overrides arguments: {' '.join(extra_args)}", exit_code=code)
    if not dry_run:
        brew = shutil.which("brew") or str(settings.homebrew_prefix / "bin" / "brew")
        raw_profile_state = getattr(profile, "state_dir", None)
        version_root = (
            Path(str(raw_profile_state)).expanduser()
            if isinstance(raw_profile_state, (str, Path)) and str(raw_profile_state).strip()
            else state_dir()
        )
        try:
            outcome = cpa_chores.restart_if_changed(
                settings.homebrew_prefix,
                version_root / "cpa" / "cliproxyapi-version.json",
                brew=brew,
                restart=cpa_chores.restart_service,
            )
        except OSError as exc:
            return _result("failed", str(exc))
        if outcome == "restarted":
            actions.append("restarted cliproxyapi after an upgrade")
    rc = cpa_sync.run(
        parsed,
        out=lambda text, err: lines.append((text, err)),
    )
    warnings = [text for text, err in lines if err]
    actions += [text for text, err in lines if not err]
    if rc:
        return _result("failed", warnings[-1] if warnings else "CPA overrides failed", actions=actions)
    return _result("changed" if actions else "ok", actions=actions, warnings=warnings)


def run_cpa_session_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> Result:
    """OpenCode session header mapping on CPA's openai-compatibility providers."""
    del runner
    settings = resolve_cpa_settings(profile)
    conf = settings.cpa_conf or Path(cpa_sync.default_paths()["conf"])
    outcome, count = cpa_chores.ensure_opencode_session(conf, check=dry_run)
    if outcome == "no_opencode_provider":
        return _result("ok", warnings=[f"{count} openai-compatibility entries, none with prefix opencode"])
    return _result(
        {"not_installed": "skipped", "unchanged": "ok", "update_needed": "changed", "updated": "changed"}[outcome],
        actions=[] if outcome in ("unchanged", "not_installed") else [f"OpenCode session mapping: {outcome} ({count} providers)"],
    )


def run_fingerprint_step(
    settings: CpaSettings,
    *,
    dry_run: bool,
    extra_args: Sequence[str] | cpa_fingerprint.FingerprintOptions = (),
) -> Result:
    """CPA Claude fingerprint sync using typed ``FingerprintOptions`` or one-pass ``extra_args`` parsing."""
    if isinstance(extra_args, cpa_fingerprint.FingerprintOptions):
        opts = extra_args
    elif extra_args:
        parser = cpa_fingerprint.add_fingerprint_options(
            cpa_fingerprint.argparse.ArgumentParser(prog="cpa-fingerprint", add_help=False, allow_abbrev=False),
            include_dry_run=True,
        )
        try:
            opts = cpa_fingerprint.fingerprint_options_from_namespace(parser.parse_args(list(extra_args)))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
            return _result("failed", f"invalid cpa fingerprint arguments: {' '.join(extra_args)}", exit_code=code)
    else:
        opts = cpa_fingerprint.FingerprintOptions()
    if dry_run or opts.dry_run:
        return _result("ok", "fingerprint sync measures the local client; skipped in a dry run")
    conf = opts.conf or settings.cpa_conf or Path(cpa_sync.default_paths()["conf"])
    baseline = opts.baseline if opts.baseline is not None else settings.gateway_client_baseline
    no_restart = opts.no_restart or os.environ.get("CPA_FP_NO_RESTART") == "1"
    lines: list[tuple[str, bool]] = []
    rc = cpa_fingerprint.run(
        conf,
        baseline,
        claude=opts.claude or shutil.which("claude"),
        brew=opts.brew or shutil.which("brew") or "/opt/homebrew/bin/brew",
        restart=not no_restart,
        out=lambda text, err: lines.append((text, err)),
    )
    warnings = [text for text, err in lines if err]
    actions = [text for text, err in lines if not err]
    return _result(
        "failed" if rc else "ok",
        warnings[-1] if rc and warnings else "",
        actions=actions,
        warnings=warnings,
        exit_code=rc,
    )


def run_cpa_fingerprint_phase(
    profile: Any,
    *,
    dry_run: bool,
    fingerprint_args: Sequence[str] = (),
    runner: Any = None,
) -> Result:
    """Measure local Claude client fingerprint and synchronize CPA's v8 header defaults."""
    del runner
    return run_fingerprint_step(resolve_cpa_settings(profile), dry_run=dry_run, extra_args=fingerprint_args)


def run_sweep_leftovers_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> Result:
    """Remove CPA request-body folders left by restarts."""
    del runner
    settings = resolve_cpa_settings(profile)
    auth = settings.cpa_auth_dir or Path(cpa_sync.default_paths()["auth_dir"])
    if dry_run:
        return _result("ok", "leftover sweep skipped in a dry run")
    counts = cpa_chores.sweep_leftovers(auth, cpa_chores.cpa_started_at())
    warnings = [f"{counts['odd']} leftover folders with unexpected contents were kept"] if counts["odd"] else []
    if counts["removed"]:
        return _result(
            "changed",
            actions=[f"removed {counts['removed']} request-body folders ({counts['freed'] / 1048576:.1f} MB)"],
            warnings=warnings,
        )
    return _result("ok", warnings=warnings)
