"""Orchestrator entry points: the container update phase and the docker groups of the managed-state listing."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mpcore.process import ProcessResult

from . import prune
from .lifecycle import ContainerManager, Ports, StepResult
from .runtime import base_path
from .settings import module_enabled, profile_view, resolve_profile


class PhaseResult(BaseModel):
    """Outcome of the container phase; `ok` is false when a step failed and later steps did not run."""

    model_config = ConfigDict(frozen=True)

    phase: str = "containers"
    ok: bool
    dry_run: bool
    skipped: bool = False
    steps: list[StepResult] = Field(default_factory=list)
    error: str | None = None

    @property
    def status(self) -> str:
        """'skipped', 'ok' or 'failed' for orchestrator summaries."""
        return "skipped" if self.skipped else ("ok" if self.ok else "failed")


def _ports(ports: Ports | None, runner: Callable[..., ProcessResult] | None) -> Ports:
    chosen = ports or Ports()
    return replace(chosen, run=runner) if runner is not None else chosen


PhaseOperation = Literal["upgrade", "sync"]


def run_container_phase(
    operation: PhaseOperation, profile: object, *, dry_run: bool = False,
    runner: Callable[..., ProcessResult] | None = None, ports: Ports | None = None,
    home: Path | None = None, stacks: Sequence[str] = (),
) -> PhaseResult:
    """Run the container ``upgrade`` or ``sync`` phase for a profile; disabled is a no-op."""
    if operation not in ("upgrade", "sync"):
        raise ValueError(f"Unsupported container phase operation: {operation!r}")
    view = profile_view(profile)
    if not module_enabled(view):
        return PhaseResult(ok=True, dry_run=dry_run, skipped=True)
    effective = _ports(ports, runner)
    resolved = resolve_profile(view, home=home, environ=effective.environ)
    manager = ContainerManager(resolved, effective, dry_run=dry_run)
    try:
        with manager:
            (manager.sync if operation == "sync" else manager.upgrade)(stacks)
    except (RuntimeError, OSError, ValueError) as exc:
        failed = StepResult(name="containers", status="failed", detail=str(exc))
        return PhaseResult(ok=False, dry_run=dry_run, steps=[*manager.steps, failed], error=str(exc))
    return PhaseResult(ok=all(step.status != "failed" for step in manager.steps), dry_run=dry_run,
                       steps=list(manager.steps))


def run_docker_phase(profile: object, **kwargs: object) -> PhaseResult:
    """Routine container update for a profile; a disabled module has no effects at all."""
    return run_container_phase("upgrade", profile, **kwargs)  # type: ignore[arg-type]


def run_docker_sync(profile: object, **kwargs: object) -> PhaseResult:
    """Config, data-directory, and static/secret projection sync (never builds, pulls, or starts containers)."""
    return run_container_phase("sync", profile, **kwargs)  # type: ignore[arg-type]


def list_inventory(profile: object, *, runner: Callable[..., ProcessResult] | None = None,
                   ports: Ports | None = None, home: Path | None = None) -> dict[str, dict[str, list[str]]]:
    """Docker groups of the managed-state listing, read-only.

    Sections: selection (docker/runtime, docker/stack, docker/image), dependencies (docker), pending_deletion
    (docker: platform projects that are no longer enabled) and missing (docker/runtime when no CLI,
    docker/stack-path for enabled stacks without a compose file).
    """
    empty = {"selection": {"docker/runtime": [], "docker/stack": [], "docker/image": []},
             "dependencies": {"docker": []}, "pending_deletion": {"docker": []},
             "missing": {"docker/runtime": [], "docker/stack-path": []}}
    view = profile_view(profile)
    if not module_enabled(view):
        return empty
    effective = _ports(ports, runner)
    resolved = resolve_profile(view, home=home, environ=effective.environ)
    stacks = resolved.enabled_stacks
    inventory: dict[str, dict[str, list[str]]] = {
        "selection": {"docker/runtime": ["docker-cli"], "docker/stack": sorted(s.name for s in stacks),
                      "docker/image": sorted(i.name for i in resolved.enabled_images)},
        "dependencies": {"docker": []},
        "pending_deletion": {"docker": []},
        "missing": {"docker/runtime": [], "docker/stack-path": sorted(s.name for s in stacks
                                                                       if not s.compose_file.is_file())},
    }
    path = base_path(resolved.home, resolved.settings.orbstack_app, effective.environ.get("PATH", ""))
    if shutil.which("docker", path=path) is None:
        inventory["missing"]["docker/runtime"] = ["docker-cli"]
        return inventory
    with ContainerManager(resolved, effective, dry_run=True) as manager:
        if not manager._daemon_status()[0]:
            return inventory
        prefix = resolved.settings.project_prefix
        declared = [stack.project_name for stack in stacks]
        try:
            strays = prune.plan_strays(partial(manager._docker, client=False), manager.context,
                                      prefix=prefix, retained=declared)
        except RuntimeError:
            return inventory
        inventory["pending_deletion"]["docker"] = [project[len(prefix):] for project in strays]
    return inventory

