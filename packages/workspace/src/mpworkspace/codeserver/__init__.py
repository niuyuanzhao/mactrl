"""Code-server ownership, LaunchAgent entrypoint, release installer, and lifecycle actions.

Standalone within ``mpworkspace``: depends only on ``mpcore`` and ``httpx`` (zero
``mpcli`` or ``mphost`` imports).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import socket
import time
from typing import Any

import httpx

from mpcore.http_guard import EgressPolicy, resolve_egress_url
from mpcore.launchd import (
    LaunchdAdapter,
    ServiceSpec,
    default_dependents_probe,
    deferred_retired_for,
    retire_legacy_services,
)
from mpcore.process import run_argv
from mpcore.reconcile import Reconciler, ResourceItem
from mpcore.resource import ResourceError, ResourceSpec, SnapshotLoader

from . import codeserver, codeserver_agent, codeserver_install
from .codeserver import CodeServerOwner
from .codeserver_agent import build_codeserver_argv, enable_dataless_materialization
from .codeserver_install import (
    CheckReport,
    CodeServerSettings,
    InstallResult,
    Release,
    check,
    config_exposure_problem,
    install,
    installed_version,
    purge,
    render_config,
    resolve_release,
    settings_drift,
    uninstall,
)

DEFAULT_CODESERVER_LABEL = "org.macos-platform.codeserver"
_GITHUB_JSON = {"Accept": "application/vnd.github+json"}
_CODESERVER_PATHS = ("dist_root", "cache_dir", "config_path", "user_data_dir", "settings_source", "extensions_dir")
_LISTEN_ATTEMPTS = 24
_LISTEN_INTERVAL_S = 0.5
_ALLOWED_RELEASE_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})


def _port_reachable(port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_listening(port: int, probe: Callable[[int], bool], sleep: Callable[[float], None]) -> bool:
    for attempt in range(_LISTEN_ATTEMPTS):
        if probe(port):
            return True
        if attempt + 1 < _LISTEN_ATTEMPTS:
            sleep(_LISTEN_INTERVAL_S)
    return False


def _default_fetch_json(url: str) -> Mapping[str, Any]:
    policy = EgressPolicy(allow_private=False, allowed_hosts=_ALLOWED_RELEASE_HOSTS)
    decision = resolve_egress_url(url, policy=policy)
    if not decision.allowed:
        raise PermissionError(f"Blocked code-server release metadata URL: {decision.reason}")
    with httpx.Client(timeout=httpx.Timeout(30.0), follow_redirects=False, trust_env=False) as client:
        resp = client.get(url, headers=_GITHUB_JSON)
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, Mapping):
        raise ValueError("Release API returned a non-object JSON payload.")
    return data


def _default_download(url: str, dest: Path) -> None:
    policy = EgressPolicy(allow_private=False, allowed_hosts=_ALLOWED_RELEASE_HOSTS)
    current = url
    with httpx.Client(timeout=httpx.Timeout(120.0), follow_redirects=False, trust_env=False) as client:
        for _ in range(5):
            decision = resolve_egress_url(current, policy=policy)
            if not decision.allowed:
                raise PermissionError(f"Blocked code-server download URL: {decision.reason}")
            with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                    current = str(resp.url.join(resp.headers["location"]))
                    continue
                resp.raise_for_status()
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("wb") as handle:
                    for chunk in resp.iter_bytes(65536):
                        handle.write(chunk)
                return
    raise RuntimeError("Too many redirects while downloading code-server archive.")


def load_codeserver_settings(path: Path) -> CodeServerSettings:
    """Load and validate a YAML/JSON/TOML code-server settings file; resolve relative paths against its directory."""
    codec = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}.get(path.suffix.lower())
    if codec is None:
        raise ValueError(f"Unsupported code-server settings file type: {path}")
    try:
        raw = SnapshotLoader(ResourceSpec(path=path, codec=codec)).load().value
    except ResourceError as exc:
        raise ValueError(str(exc)) from None
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must contain a mapping.")
    data = dict(raw)
    for key in _CODESERVER_PATHS:
        value = data.get(key)
        if isinstance(value, str) and value and not value.startswith(("/", "~/")):
            data[key] = str(path.parent / value)
    return CodeServerSettings.model_validate(data)


def codeserver_settings_from_profile(profile: Any) -> CodeServerSettings:
    """Resolve ``CodeServerSettings`` from ``profile.host.codeserver_settings`` or ``MPWORKSPACE_CODESERVER_SETTINGS``."""
    env_path = (os.environ.get("MPWORKSPACE_CODESERVER_SETTINGS") or "").strip()
    if env_path:
        return load_codeserver_settings(Path(env_path).expanduser())
    host = getattr(profile, "host", None)
    declared = getattr(host, "codeserver_settings", None) if host is not None else None
    if not declared:
        raise ValueError("No codeserver_settings file declared.")
    raw_path = Path(str(declared)).expanduser()
    if not raw_path.is_absolute():
        machine = getattr(profile, "machine", None)
        host_dir = getattr(machine, "host_dir", None) if machine is not None else None
        if host_dir:
            raw_path = Path(str(host_dir)).expanduser() / raw_path
    return load_codeserver_settings(raw_path)


def _service_gate_allows(profile: Any, label: str) -> bool:
    gates = getattr(profile, "service_modules", None)
    if not isinstance(gates, Mapping):
        return True
    gate = gates.get(label)
    if not gate:
        return True
    enabled = set(getattr(profile, "enabled_modules", ()) or ())
    return gate in enabled


def _codeserver_service(profile: Any, *, respect_gate: bool = True) -> ServiceSpec | None:
    host = getattr(profile, "host", None)
    labels = getattr(host, "labels", None) if host is not None else None
    wanted = getattr(labels, "codeserver", None) or DEFAULT_CODESERVER_LABEL
    for spec in getattr(profile, "services", []) or []:
        if spec.label == wanted:
            if respect_gate and not _service_gate_allows(profile, spec.label):
                return None
            return spec
    return None


def _codeserver_adapter(profile: Any, spec: ServiceSpec, runner: Any) -> tuple[LaunchdAdapter, ServiceSpec]:
    plist_raw = spec.plist_dir
    if plist_raw:
        target = Path(plist_raw).expanduser().resolve()
    elif getattr(profile, "state_dir", None):
        target = (Path(str(profile.state_dir)).expanduser() / "launchd").resolve()
    else:
        target = (Path.home() / "Library" / "LaunchAgents").resolve()
    host = getattr(profile, "host", None)
    anchor = getattr(host, "anchor", None) if host is not None else None
    anchor_exe = getattr(anchor, "executable", None) if anchor is not None else None
    anchors = [str(anchor_exe)] if anchor_exe else ()
    probe = default_dependents_probe(runner if runner is not None else run_argv) if anchors else None
    adapter = LaunchdAdapter(
        target,
        runner=runner,
        managed_labels=[spec.label],
        anchor_executables=anchors,
        dependents_probe=probe,
        domain=spec.domain,
    )
    return adapter, spec.model_copy(update={"plist_dir": str(target)})


def run_codeserver_action(
    profile: Any,
    action: str,
    *,
    settings: CodeServerSettings | None = None,
    home: Path | None = None,
    runner: Any = None,
    dry_run: bool = False,
    fetch_json: Callable[[str], Mapping[str, Any]] | None = None,
    download: Callable[[str, Path], None] | None = None,
    port_probe: Callable[[int], bool] = _port_reachable,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute ``install``, ``check``, ``uninstall``, or ``purge`` for code-server; return a phase dict."""
    resolved_home = home if home is not None else Path.home()
    cfg = settings if settings is not None else codeserver_settings_from_profile(profile)
    fetcher = fetch_json or _default_fetch_json
    downloader = download or _default_download

    if action == "check":
        report = check(cfg, home=resolved_home, fetch_json=fetcher)
        warnings = list(report.notes)
        if not report.listening:
            warnings.append(f"code-server is not listening on 127.0.0.1:{cfg.port}")
        if not report.config_current:
            warnings.append("config.yaml differs from the declaration")
        actions = [
            f"installed={report.installed or 'none'} wanted={report.wanted or 'unknown'} listening={report.listening}"
        ]
        if report.settings_diff:
            actions.append(report.settings_diff)
        return {
            "name": "codeserver",
            "status": "ok",
            "exit_code": 0,
            "actions": actions,
            "warnings": warnings,
            "details": {
                "installed": report.installed,
                "wanted": report.wanted,
                "listening": report.listening,
                "config_current": report.config_current,
                "settings_diff": report.settings_diff,
            },
        }

    if action in ("uninstall", "purge"):
        actions: list[str] = []
        if not dry_run:
            spec = _codeserver_service(profile, respect_gate=False)
            if spec is not None:
                adapter, normalized = _codeserver_adapter(profile, spec, runner)
                actions.append(uninstall(adapter, normalized.label))
            if action == "purge":
                actions += [f"deleted {path}" for path in purge(cfg, home=resolved_home)]
        return {
            "name": "codeserver",
            "status": "changed",
            "exit_code": 0,
            "actions": actions or [f"would {action} code-server"],
            "warnings": [],
        }

    if action != "install":
        raise ValueError(f"Unknown codeserver action {action!r}.")

    result = install(cfg, home=resolved_home, fetch_json=fetcher, download=downloader, dry_run=dry_run)
    actions = [f"code-server {result.version}"] + [f"pruned {item}" for item in result.pruned]
    spec = _codeserver_service(profile)
    if spec is None:
        changed = result.restart_needed or result.settings_seeded or bool(result.pruned)
        return {
            "name": "codeserver",
            "status": "changed" if changed else "ok",
            "exit_code": 0,
            "actions": actions,
            "warnings": list(result.notes),
        }

    adapter, normalized = _codeserver_adapter(profile, spec, runner)
    desired = [ResourceItem(id=normalized.label, desired_state=normalized)]
    retired_labels = tuple((getattr(profile, "service_retired_labels", None) or {}).get(normalized.label, ()))
    if dry_run:
        retired = retire_legacy_services(adapter, retired_labels, dry_run=True) if retired_labels else []
        plan = Reconciler().plan(adapter, desired)
        actions += [f"retire legacy LaunchAgent {label}" for label in retired]
        actions += [f"{step.op} LaunchAgent {step.id}" for step in plan.actions if step.op != "noop"]
        changed = result.restart_needed or result.settings_seeded or bool(result.pruned) or plan.has_changes or bool(retired)
        return {
            "name": "codeserver",
            "status": "changed" if changed else "ok",
            "exit_code": 0,
            "actions": actions,
            "warnings": list(result.notes),
        }

    retired = retire_legacy_services(adapter, retired_labels, dry_run=False) if retired_labels else []
    if retired:
        actions.extend(f"retired legacy LaunchAgent {label}" for label in retired)
    blocked_retired = deferred_retired_for(adapter, normalized.label, retired_labels) if retired_labels else []
    if blocked_retired:
        legacy_label, deferral = blocked_retired[0]
        return {
            "name": "codeserver",
            "status": "failed",
            "exit_code": 1,
            "actions": actions,
            "warnings": list(result.notes),
            "message": (
                f"{normalized.label}: deferred because retired legacy service {legacy_label} "
                f"(anchor pid={deferral.anchor_pid}, dependents={deferral.dependents}) is still active"
            ),
        }
    reconciled = Reconciler().apply(adapter, desired)
    if normalized.label in adapter.deferred:
        return {
            "name": "codeserver",
            "status": "failed",
            "exit_code": 1,
            "actions": actions,
            "warnings": list(result.notes),
            "message": f"{normalized.label}: plist updated; reload deferred while processes depend on its anchor",
        }
    if reconciled.errors or not reconciled.verified:
        return {
            "name": "codeserver",
            "status": "failed",
            "exit_code": 1,
            "actions": actions,
            "warnings": list(result.notes),
            "message": f"{normalized.label} did not converge: {'; '.join(reconciled.errors) or 'not active'}",
        }
    agent_changed = bool(reconciled.applied or retired)
    if reconciled.applied:
        actions.append(f"reconciled {normalized.label} ({', '.join(step.op for step in reconciled.applied)})")
    elif result.restart_needed or not port_probe(cfg.port):
        actions.append(f"restarted {normalized.label} ({adapter.restart(normalized.label)})")
        agent_changed = True
    if not _wait_listening(cfg.port, port_probe, sleep):
        return {
            "name": "codeserver",
            "status": "failed",
            "exit_code": 1,
            "actions": actions,
            "warnings": list(result.notes),
            "message": f"code-server is not listening on 127.0.0.1:{cfg.port}; check launchctl print gui/<uid>/{normalized.label}",
        }
    changed = result.restart_needed or result.settings_seeded or bool(result.pruned) or agent_changed
    return {
        "name": "codeserver",
        "status": "changed" if changed else "ok",
        "exit_code": 0,
        "actions": actions,
        "warnings": list(result.notes),
    }


def run_codeserver_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> dict[str, Any]:
    """Roll code-server to the declared release; skipped when no codeserver_settings is configured."""
    host = getattr(profile, "host", None)
    if not (os.environ.get("MPWORKSPACE_CODESERVER_SETTINGS") or getattr(host, "codeserver_settings", None)):
        return {"name": "codeserver", "status": "skipped", "exit_code": 0, "message": "code-server is not declared."}
    try:
        return run_codeserver_action(profile, "install", runner=runner, dry_run=dry_run)
    except (OSError, RuntimeError, ValueError, PermissionError) as exc:
        return {"name": "codeserver", "status": "failed", "exit_code": 1, "message": str(exc)}


__all__ = [
    "CheckReport",
    "CodeServerOwner",
    "CodeServerSettings",
    "DEFAULT_CODESERVER_LABEL",
    "InstallResult",
    "Release",
    "build_codeserver_argv",
    "check",
    "codeserver",
    "codeserver_agent",
    "codeserver_install",
    "codeserver_settings_from_profile",
    "config_exposure_problem",
    "enable_dataless_materialization",
    "install",
    "installed_version",
    "load_codeserver_settings",
    "purge",
    "render_config",
    "resolve_release",
    "run_codeserver_action",
    "run_codeserver_phase",
    "settings_drift",
    "uninstall",
]
