"""Ordered machine phases, lazy plug-in resolution, and the failure-tolerant sync orchestrator."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import importlib
import inspect
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PhaseStatus = Literal["ok", "changed", "failed", "skipped", "not_installed"]
PhaseKind = Literal["gate", "step", "probe", "cleanup", "client"]
_STATUSES = ("ok", "changed", "failed", "skipped", "not_installed")


class PhaseResult(BaseModel):
    """Outcome of one phase; `actions` lists what was done (or would be done in a dry run)."""

    model_config = ConfigDict(frozen=True)

    name: str
    status: PhaseStatus
    message: str = ""
    actions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    details: dict[str, Any] = Field(default_factory=dict)
    exit_code: int = 0

    @model_validator(mode="before")
    @classmethod
    def _failure_code(cls, data: Any) -> Any:
        # A failed phase always carries a nonzero code, whoever constructed it.
        if isinstance(data, dict) and data.get("status") in ("failed", "not_installed") and not data.get("exit_code"):
            return {**data, "exit_code": 1}
        return data

    @property
    def failed(self) -> bool:
        """True when the phase did not complete its job."""
        return self.status in ("failed", "not_installed")


@dataclass(frozen=True)
class PhaseSpec:
    """Registry row: `target` is `package.module:callable` taking `(profile, *, dry_run)`."""

    name: str
    target: str
    kind: PhaseKind = "step"
    title: str = ""


# Built-in generic macOS upkeep phases. Gates stop later phases when they fail (later phases
# depend on Homebrew and the managed Python); probes and cleanups only warn; a client phase's
# exit code becomes the process exit code. External tools are added via profile `external_phases`.
PHASES: tuple[PhaseSpec, ...] = (
    PhaseSpec("plugins-fetch", "mpcli.plugins:run_fetch_plugins_phase", "gate",
              "Fetch or update remote GitHub plugin repositories into cache"),
    PhaseSpec("brew-upgrade", "mpcli.brew:run_upgrade_phase", "gate",
              "Homebrew update, bundle install and cleanup, upgrade"),
    PhaseSpec("unquarantine", "mpcli.brew:run_unquarantine_phase", "cleanup",
              "Strip quarantine from cask payloads before anything launches them"),
    PhaseSpec("brew-cleanup", "mpcli.brew:run_cleanup_phase", "gate",
              "Homebrew autoremove and cleanup --prune=all"),
    PhaseSpec("prune-cask-installers", "mpcli.brew:run_prune_installers_phase", "cleanup",
              "Delete pkg installers that casks leave in the Caskroom"),
    PhaseSpec("prune-stale-dbus-agent", "mpcli.brew:run_prune_dbus_phase", "cleanup",
              "Remove a D-Bus session agent whose daemon is gone"),
    PhaseSpec("python", "mpcli.toolchains.python:run_phase", "gate",
              "Managed CPython and exact package sync"),
    PhaseSpec("node", "mpcli.toolchains.node:run_phase", "step", "Node LTS and npm globals"),
    PhaseSpec("rust", "mpcli.toolchains.rust:run_phase", "step", "Rust stable toolchain"),
    PhaseSpec("github-apps", "mpcli.installers.apps:run_github_apps_phase", "step", "GitHub release apps"),
    PhaseSpec("sourceforge-apps", "mpcli.installers.apps:run_sourceforge_apps_phase", "step", "SourceForge apps"),
    PhaseSpec("pake", "mpcli.installers.apps:run_pake_phase", "step", "Pake web apps"),
    PhaseSpec("fonts", "mpcli.installers.fonts:run_fonts_phase", "step", "TeX Live font registration"),
    PhaseSpec("zsh-plugins", "mpcli.shell:run_plugins_phase", "step", "Zsh plugins"),
    PhaseSpec("zsh", "mpcli.shell:run_zsh_phase", "step", "Zsh startup files"),
    PhaseSpec("hammerspoon", "mpcli.installers.hammerspoon:run_hammerspoon_phase", "step", "Hammerspoon loader"),
    PhaseSpec("tmux", "mphost.phase:run_tmux_phase", "step", "tmux configuration check"),
    PhaseSpec("host", "mpcli.host:run_host_sync", "probe",
              "TCC anchor ensure-if-missing and Full Disk Access / tmux anchoring probe (never re-signs)"),
    PhaseSpec("services", "mpcli.main:run_services_phase", "step",
              "Reconcile declared LaunchAgents and emit LaunchDaemon runbooks"),
    PhaseSpec("restart-stale", "mphost.phase:run_stale_phase", "step",
              "Restart services running replaced executables"),
)
PHASE_NAMES = frozenset(spec.name for spec in PHASES)


class TargetUnavailable(Exception):
    """The module that provides a phase or command is not installed."""


def resolve_target(target: str) -> Callable[..., Any]:
    """Import `module:attr` lazily; raise TargetUnavailable only when that module is absent."""
    module_name, _, attr = target.partition(":")
    if not module_name or not attr:
        raise ValueError(f"Invalid target {target!r}; expected 'module:callable'.")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # A missing transitive dependency is a broken install, not an absent module.
        missing = exc.name or ""
        if missing == module_name or module_name.startswith(f"{missing}."):
            raise TargetUnavailable(f"{module_name} is not installed.") from None
        raise
    function = getattr(module, attr, None)
    if not callable(function):
        raise TargetUnavailable(f"{module_name} does not provide {attr}; not installed.")
    return function


def _accepts(function: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def coerce_result(name: str, raw: Any) -> PhaseResult:
    """Normalize a plug-in return value (PhaseResult, mapping, or object with status/ok)."""
    if isinstance(raw, PhaseResult):
        return raw if raw.name == name else raw.model_copy(update={"name": name})
    data: Mapping[str, Any]
    if isinstance(raw, Mapping):
        data = raw
    elif raw is not None and (hasattr(raw, "status") or hasattr(raw, "ok")):
        data = {key: getattr(raw, key) for key in
                ("status", "ok", "message", "actions", "warnings", "details", "exit_code", "changed", "notes",
                 "failures", "privileged_runbook", "error", "steps") if hasattr(raw, key)}
    else:
        return PhaseResult(name=name, status="failed", message=f"Phase returned an unsupported result: {type(raw).__name__}.")
    status = data.get("status")
    if status not in _STATUSES:
        if "ok" not in data:
            return PhaseResult(name=name, status="failed", message="Phase result has neither a status nor ok.")
        status = ("changed" if data.get("changed") else "ok") if data["ok"] else "failed"
    exit_code = data.get("exit_code")
    # Results that report `notes`/`failures` lists (host phases) map onto actions and message.
    message = str(data.get("message") or data.get("error")
                  or "; ".join(str(item) for item in data.get("failures") or ()))
    steps = [" ".join(str(part) for part in (getattr(step, "name", ""), getattr(step, "status", ""),
                                             getattr(step, "detail", "")) if part)
             for step in data.get("steps") or ()]
    details = dict(data.get("details") or {})
    if data.get("privileged_runbook"):
        details["privileged_runbook"] = str(data["privileged_runbook"])
    return PhaseResult(
        name=name, status=status, message=message,
        actions=tuple(str(item) for item in (*(data.get("actions") or ()), *(data.get("notes") or ()), *steps)),
        warnings=tuple(str(item) for item in data.get("warnings") or ()),
        details=details,
        exit_code=int(exit_code) if isinstance(exit_code, int) and not isinstance(exit_code, bool)
        else (1 if status == "failed" else 0),
    )


def run_phase_spec(spec: Any, profile: Any, *, dry_run: bool, runner: Any = None) -> PhaseResult:
    """Run one built-in or external phase; absent modules/binaries yield not_installed/skipped."""
    if not isinstance(spec, PhaseSpec) and hasattr(spec, "argv"):
        from mpcli.plugins import run_external_phase

        return run_external_phase(spec, profile, dry_run=dry_run, runner=runner)
    try:
        function = resolve_target(spec.target)
    except TargetUnavailable as exc:
        return PhaseResult(name=spec.name, status="not_installed", message=str(exc), exit_code=1)
    except (ImportError, ValueError) as exc:
        return PhaseResult(name=spec.name, status="failed", message=f"Cannot load {spec.target}: {exc}", exit_code=1)
    kwargs: dict[str, Any] = {"dry_run": dry_run}
    if runner is not None and _accepts(function, "runner"):
        kwargs["runner"] = runner
    try:
        raw = function(profile, **kwargs)
    except Exception as exc:  # noqa: BLE001 - one failing phase must not stop the run
        return PhaseResult(name=spec.name, status="failed", message=f"{type(exc).__name__}: {exc}", exit_code=1)
    return coerce_result(spec.name, raw)


@dataclass
class SyncReport:
    """All phase results plus the derived process exit code and any ignored soft anchor edges."""

    results: list[PhaseResult] = field(default_factory=list)
    kinds: dict[str, PhaseKind] = field(default_factory=dict)
    retries_of: dict[str, str] = field(default_factory=dict)
    ignored_edges: tuple[Any, ...] = ()

    def _superseded_failures(self) -> set[str]:
        """Initial phase names whose failure was resolved by a later succeeding retry phase."""
        succeeded_retries = {
            target
            for result in self.results
            if not result.failed and result.status != "skipped"
            for target in (self.retries_of.get(result.name),)
            if target
        }
        return succeeded_retries

    @property
    def failures(self) -> list[PhaseResult]:
        """Results that count toward a nonzero exit (gate, step, and unresolved client failures)."""
        superseded = self._superseded_failures()
        return [
            result
            for result in self.results
            if result.failed
            and result.name not in superseded
            and self.kinds.get(result.name) in ("gate", "step", "client")
        ]

    @property
    def exit_code(self) -> int:
        """Unresolved client failure code first, then 1 for any counted failure."""
        superseded = self._superseded_failures()
        for result in self.results:
            if (
                self.kinds.get(result.name) == "client"
                and result.failed
                and result.name not in superseded
            ):
                return result.exit_code or 1
        return 1 if self.failures else 0

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready report."""
        payload: dict[str, Any] = {
            "ok": self.exit_code == 0,
            "exit_code": self.exit_code,
            "results": [result.model_dump(mode="json") for result in self.results],
            "failed": [result.name for result in self.failures],
        }
        if self.ignored_edges:
            payload["ignored_edges"] = [
                {"phase": edge.phase, "direction": edge.direction, "target": edge.target}
                for edge in self.ignored_edges
            ]
        return payload


def select_phases(
    only: Iterable[str] = (),
    skip: Iterable[str] = (),
    external: Sequence[Any] = (),
) -> tuple[list[Any], set[str]]:
    """Merge built-in + external phases, validate names, and return ordered selection plus skip set."""
    if external:
        from mpcli.plugins import merge_phase_order

        combined: list[Any] = merge_phase_order(PHASES, external)
    else:
        combined = list(PHASES)
    valid_names = {spec.name for spec in combined}
    only_set, skip_set = set(only), set(skip)
    unknown = (only_set | skip_set) - valid_names
    if unknown:
        raise ValueError(f"Unknown phase name(s): {', '.join(sorted(unknown))}.")
    selected = [spec for spec in combined if not only_set or spec.name in only_set]
    return selected, skip_set


def _spec_label(spec: Any) -> str:
    if spec.title:
        return spec.title
    if isinstance(spec, PhaseSpec):
        return spec.target
    return " ".join(getattr(spec, "argv", ()))


def _retries_map(specs: Sequence[Any]) -> dict[str, str]:
    """Map `<phase>-retry` client/step phases (or explicit `retries_phase`) to their initial phase name."""
    names = {spec.name for spec in specs}
    mapping: dict[str, str] = {}
    for spec in specs:
        explicit = getattr(spec, "retries_phase", None)
        if isinstance(explicit, str) and explicit in names:
            mapping[spec.name] = explicit
            continue
        if spec.kind == "client" and spec.name.endswith("-retry"):
            base = spec.name.removesuffix("-retry")
            if base in names:
                mapping[spec.name] = base
    return mapping


def run_sync(
    profile: Any, *, dry_run: bool = False, runner: Any = None, only: Iterable[str] = (),
    skip: Iterable[str] = (), keep_going: bool = False,
    reporter: Callable[[str], None] = lambda line: None,
    phases: Iterable[Any] | None = None,
) -> SyncReport:
    """Run phases in order; record failures and continue, except after a failed gate."""
    from mpcli.plugins import plan_phase_order, resolve_profile_plugins

    configured_skip = set(getattr(getattr(profile, "machine", None), "skip_phases", ()) or ())
    only_tuple = tuple(only)
    external_phases = resolve_profile_plugins(profile).phases
    ignored_edges: tuple[Any, ...] = ()
    if phases is None:
        plan = plan_phase_order(PHASES, external_phases) if external_phases else None
        if plan is not None:
            ignored_edges = plan.ignored_edges
        selected, skip_set = select_phases(only_tuple, set(skip) | configured_skip, external=external_phases)
    else:
        selected, skip_set = list(phases), set(skip) | configured_skip
    report = SyncReport(
        kinds={spec.name: spec.kind for spec in selected},
        retries_of=_retries_map(selected),
        ignored_edges=ignored_edges,
    )
    if dry_run and ignored_edges:
        for edge in ignored_edges:
            reporter(
                f"note: ignored soft {edge.direction} anchor on phase {edge.phase!r} "
                f"(target {edge.target!r} is not loaded)"
            )
    blocked_by: str | None = None
    ran_names: set[str] = set()
    idx = 0
    while idx < len(selected):
        spec = selected[idx]
        idx += 1
        reporter(f"==> [{idx}/{len(selected)}] {spec.name}: {_spec_label(spec)}")
        if spec.name in skip_set:
            result = PhaseResult(name=spec.name, status="skipped", message="Skipped by configuration.")
        elif blocked_by is not None:
            result = PhaseResult(name=spec.name, status="skipped", message=f"Skipped: gate {blocked_by} failed.")
        else:
            result = run_phase_spec(spec, profile, dry_run=dry_run, runner=runner)
        ran_names.add(spec.name)
        report.results.append(result)
        for action in result.actions:
            reporter(f"    {'would ' if dry_run else ''}{action}")
        for warning in result.warnings:
            reporter(f"    warning: {warning}")
        if result.failed and spec.kind in ("probe", "cleanup"):
            reporter(f"    warning ({spec.kind}, not counted): {result.message}")
        elif result.status != "ok" or result.message:
            reporter(f"    {result.status}: {result.message}" if result.message else f"    {result.status}")
        if result.failed and spec.kind == "gate" and not keep_going:
            blocked_by = spec.name
        elif (
            phases is None
            and not dry_run
            and spec.name == "plugins-fetch"
            and result.status == "changed"
            and blocked_by is None
        ):
            # Newly fetched GitHub plugins may contribute new phases; re-resolve and splice them in.
            refreshed_external = resolve_profile_plugins(profile).phases
            refreshed_plan = plan_phase_order(PHASES, refreshed_external) if refreshed_external else None
            if refreshed_plan is not None:
                report.ignored_edges = refreshed_plan.ignored_edges
            refreshed_selected, _ = select_phases(only_tuple, set(skip) | configured_skip, external=refreshed_external)
            remaining = [item for item in refreshed_selected if item.name not in ran_names]
            selected = [*selected[:idx], *remaining]
            for item in remaining:
                report.kinds[item.name] = item.kind
            report.retries_of = _retries_map(selected)
    failures = report.failures
    if failures:
        reporter(f"==> Failed phases (gate {blocked_by} failed; later phases were skipped):" if blocked_by
                 else "==> Failed phases (the other phases ran to completion):")
        for result in failures:
            reporter(f"  - {result.name} ({result.status}, rc={result.exit_code}): {result.message}")
    return report
