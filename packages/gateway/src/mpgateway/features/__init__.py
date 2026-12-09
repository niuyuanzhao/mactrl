"""Feature-record syncs for the gateway: extract client and proxy facts from installed binaries.

Phase entry points follow the ``macctl`` contract ``(profile, *, dry_run, runner=None) -> mapping``.
The gateway settings directory is taken from the profile's ``containers.gateway.settings_dir``
(falling back to ``<state_dir>/gateway/settings``); without one the phase is skipped.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import agy, claude, codex, model_context
from .record import SyncOutcome

__all__ = ["agy_gate_inputs", "resolve_settings_dir", "run_agy_features_phase", "run_agy_gate_phase", "run_claude_features_phase",
           "run_codex_features_phase", "run_model_context_phase"]


def _get(source: Any, key: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(key)
    return getattr(source, key, None)


def resolve_settings_dir(profile: Any = None, *, env: Mapping[str, str] | None = None) -> Path | None:
    """Gateway settings directory from env, profile, or ``MPGATEWAY_CPA_SETTINGS`` parent, when it exists on disk."""
    import os

    source = os.environ if env is None else env
    explicit = (source.get("MPGATEWAY_SETTINGS_DIR") or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_dir():
            return candidate
    if profile is not None:
        gateway = _get(_get(profile, "containers"), "gateway")
        declared = _get(gateway, "settings_dir")
        state_dir = _get(profile, "state_dir")
        candidate = Path(str(declared)).expanduser() if declared else (
            Path(str(state_dir)).expanduser() / "gateway" / "settings" if state_dir else None)
        if candidate is not None and candidate.is_dir():
            return candidate
    for env_key in ("MPGATEWAY_CPA_SETTINGS", "MPCLAUDE_SETTINGS"):
        cpa_path = (source.get(env_key) or "").strip()
        if cpa_path:
            parent = Path(cpa_path).expanduser().parent
            if parent.is_dir():
                return parent
    return None


def _binary(profile: Any, key: str) -> str | None:
    value = _get(_get(_get(profile, "containers"), "gateway"), key)
    return str(value) if value else None


def run_model_context_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> dict[str, Any]:
    """Re-extract ``model-context.json`` from the installed CLIProxyAPI binary."""
    settings = resolve_settings_dir(profile)
    if settings is None:
        return SyncOutcome("skipped", True, "gateway settings directory is not configured").as_phase()
    path = settings / "model-context.json"
    if not path.is_file():
        return SyncOutcome("skipped", True, "model-context.json is absent from the settings directory").as_phase()
    return model_context.sync(path, binary=_binary(profile, "cliproxyapi_binary"), check=dry_run).as_phase()


def run_codex_features_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> dict[str, Any]:
    """Re-extract ``codex-features.json`` from the installed Codex binary."""
    settings = resolve_settings_dir(profile)
    if settings is None:
        return SyncOutcome("skipped", True, "gateway settings directory is not configured").as_phase()
    return codex.sync(settings / "codex-features.json", binary=_binary(profile, "codex_binary"),
                      check=dry_run).as_phase()


def run_claude_features_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> dict[str, Any]:
    """Re-extract ``claude-code-features.json`` from the installed Claude Code binary."""
    settings = resolve_settings_dir(profile)
    if settings is None:
        return SyncOutcome("skipped", True, "gateway settings directory is not configured").as_phase()
    path = settings / "claude-code-features.json"
    if not path.is_file():
        return SyncOutcome("skipped", True, "claude-code-features.json is absent from the settings directory").as_phase()
    return claude.sync(path, binary=_binary(profile, "claude_binary"), check=dry_run, runner=runner).as_phase()


def run_agy_features_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> dict[str, Any]:
    """Re-extract ``agy-features.json`` from the installed Antigravity and CLIProxyAPI binaries."""
    del runner
    settings = resolve_settings_dir(profile)
    if settings is None:
        return SyncOutcome("skipped", True, "gateway settings directory is not configured").as_phase()
    return agy.sync(
        settings / "agy-features.json",
        desktop_path=_binary(profile, "antigravity_binary"),
        cli_path=_binary(profile, "antigravity_cli_binary"),
        cpa_path=_binary(profile, "cliproxyapi_binary"),
        check=dry_run,
    ).as_phase()


def agy_gate_inputs(settings: Path) -> tuple[Path, Path] | None:
    """Locate both standard feature records in a configured settings directory."""
    paths = settings / "claude-code-features.json", settings / "agy-features.json"
    return paths if all(path.is_file() for path in paths) else None


def run_agy_gate_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> dict[str, Any]:
    """Run the read-only two-sided gate after both feature sync phases."""
    del dry_run, runner  # This phase never writes or spawns a process.
    settings = resolve_settings_dir(profile)
    if settings is None:
        return SyncOutcome("skipped", True, "gateway settings directory is not configured").as_phase()
    paths = agy_gate_inputs(settings)
    if paths is None:
        return SyncOutcome("skipped", True, "both feature records are required for the wire audit").as_phase()

    from .agy_gate import run_gate

    report = run_gate(*paths)
    warnings = list(report["warnings"])
    if not report["ok"]:
        warnings.extend(f"[{item['side']}] {item['key']}: {item['message']}" for item in report["failures"])
        outcome = SyncOutcome("failed", False, f"wire audit found {len(report['failures'])} issue(s)",
                              exit_code=1, details=report)
    else:
        outcome = SyncOutcome("ok", True, details=report)
    return {**outcome.as_phase(), "warnings": warnings}
