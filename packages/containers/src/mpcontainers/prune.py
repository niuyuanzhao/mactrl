"""Removal of undeclared Compose projects, orphan images and unused Docker resources."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mpcore.process import ProcessResult

from .compose import PROJECT_LABEL, _succeeded as _ok, observe_labelled_containers

DockerCall = Callable[[Sequence[str], float], ProcessResult]
LOGIN_PROJECT_PREFIX = "gemini-web-login-"


def _lines(result: ProcessResult) -> list[str]:
    return [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]


def normalize_image_ref(ref: str) -> str:
    """Append the implicit :latest tag to an untagged, undigested reference."""
    if "@" in ref or ":" in ref.rsplit("/", 1)[-1]:
        return ref
    return f"{ref}:latest"


def compose_image_refs(project: str, model: Mapping[str, Any], *, built_only: bool = False) -> list[str]:
    """Image references of a resolved Compose model; built services without image use Compose's default name."""
    services = model.get("services")
    if not isinstance(services, Mapping):
        raise ValueError(f"Resolved Compose model for {project} has no services mapping.")
    refs: list[str] = []
    for name, service in services.items():
        service = service or {}
        built = service.get("build") is not None
        if built_only and not built:
            continue
        image = service.get("image")
        ref = normalize_image_ref(image) if isinstance(image, str) and image else (
            f"{project}-{name}:latest" if built else None)
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def compose_projects(docker: DockerCall, context: str) -> set[str]:
    """Managed project names with containers, excluding the transient login namespace."""
    result = docker(["docker", "--context", context, "ps", "--all", "--filter", f"label={PROJECT_LABEL}",
                     "--format", f'{{{{.Label "{PROJECT_LABEL}"}}}}'], 60)
    if not _ok(result):
        raise RuntimeError("Could not list Compose projects.")
    return {project for project in _lines(result) if not project.startswith(LOGIN_PROJECT_PREFIX)}


def project_containers(docker: DockerCall, context: str, project: str, *, running_only: bool = False) -> list[str]:
    """List container IDs for a Compose project; raises RuntimeError on daemon errors."""
    return observe_labelled_containers(
        lambda argv: docker(argv, 60), context, project=project, include_all=not running_only,
        operation=f"List containers of project {project}",
    )


def plan_strays(docker: DockerCall, context: str, *, prefix: str, retained: Collection[str | None]) -> list[str]:
    """Observe managed Compose projects matching ``prefix`` outside ``retained`` (read-only; excludes login helpers)."""
    keep = {project for project in retained if project}
    return sorted(p for p in compose_projects(docker, context) if p.startswith(prefix) and p not in keep)


def down_projects(
    docker: DockerCall, context: str, projects: Iterable[str], *, remove_volumes: bool,
    on_removed: Callable[[str], None] | None = None,
) -> list[str]:
    """Stop and remove whole projects by name, verifying each project is empty before invoking ``on_removed``."""
    removed = []
    for project in sorted(projects):
        argv = ["docker", "--context", context, "compose", f"--project-name={project}", "down", "--remove-orphans",
                *(("--volumes",) if remove_volumes else ())]
        if not _ok(docker(argv, 600)):
            raise RuntimeError(f"Compose down failed for project {project}.")
        if project_containers(docker, context, project):
            raise RuntimeError(f"Compose down left containers for project {project}.")
        if on_removed is not None:
            on_removed(project)
        removed.append(project)
    return removed


@dataclass(frozen=True)
class ImageKeepPolicy:
    """Label rules that keep an undeclared image.

    `owner_labels` are the current ownership labels. `legacy_owner_labels` are ownership labels of the previous
    installation; they keep an image until its owner is listed in `migrated_owners`. Images built by a Compose
    project whose name starts with `legacy_project_prefix` are rollback images and are kept while
    `keep_legacy_project_images` is true.
    """

    owner_labels: tuple[str, ...] = ()
    legacy_owner_labels: tuple[str, ...] = ()
    migrated_owners: frozenset[str] = frozenset()
    legacy_project_prefix: str | None = None
    keep_legacy_project_images: bool = True

    def keep_reason(self, labels: Mapping[str, str]) -> str | None:
        """Why an image with these labels must be kept, or None when the labels do not protect it."""
        for label in self.owner_labels:
            if labels.get(label):
                return f"owned by {labels[label]}"
        for label in self.legacy_owner_labels:
            owner = labels.get(label)
            if owner and owner not in self.migrated_owners:
                return f"legacy owner {owner} not yet migrated"
        project = labels.get(PROJECT_LABEL, "")
        if self.keep_legacy_project_images and self.legacy_project_prefix and project.startswith(
                self.legacy_project_prefix):
            return f"rollback image of legacy project {project}"
        return None


def image_labels(docker: DockerCall, context: str, ref: str) -> dict[str, str] | None:
    """Config labels of a local image, {} when it has none, None when inspection fails or is malformed."""
    probe = docker(["docker", "--context", context, "image", "inspect", "--format", "{{json .Config.Labels}}",
                    ref], 30)
    if not _ok(probe):
        return None
    try:
        labels = json.loads(probe.stdout.decode("utf-8", "replace").strip() or "null")
    except ValueError:
        return None
    if labels is None:
        return {}
    if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in labels.items()):
        return None
    return labels


def prune_orphan_images(
    docker: DockerCall, context: str, whitelist: Iterable[str], policy: ImageKeepPolicy,
) -> tuple[list[str], list[str], list[str]]:
    """Remove tagged images outside the whitelist unless the label policy or a container keeps them.

    An image whose labels cannot be read is never removed. Returns (removed, kept-with-reason, failures).
    """
    allowed = {normalize_image_ref(ref) for ref in whitelist}
    if not allowed:
        raise ValueError("Refusing to prune images with an empty whitelist.")
    listed = docker(["docker", "--context", context, "images", "--format", "{{.Repository}}:{{.Tag}}"], 60)
    if not _ok(listed):
        raise RuntimeError("Could not list images.")
    removed, kept, failures = [], [], []
    for ref in sorted({line for line in _lines(listed) if "<none>" not in line}):
        if normalize_image_ref(ref) in allowed:
            continue
        labels = image_labels(docker, context, ref)
        if labels is None:
            failures.append(f"{ref}: label check failed; kept")
            continue
        reason = policy.keep_reason(labels)
        if reason is not None:
            kept.append(f"{ref} ({reason})")
            continue
        users = docker(["docker", "--context", context, "ps", "--all", "--quiet", "--filter", f"ancestor={ref}"], 30)
        if not _ok(users):
            failures.append(f"{ref}: container check failed")
            continue
        if _lines(users):
            kept.append(f"{ref} (used by a container)")
            continue
        if _ok(docker(["docker", "--context", context, "rmi", ref], 120)):
            removed.append(ref)
        else:
            failures.append(f"{ref}: rmi failed (layers may still be referenced)")
    return removed, kept, failures


def prune_unused(docker: DockerCall, context: str, mode: Literal["light", "deep"]) -> list[str]:
    """Prune dangling images and old build cache in light mode; return failed commands."""
    base = ["docker", "--context", context]
    if mode == "light":
        # System prune also deletes stopped containers and prunes build cache without the age filter.
        commands = [[*base, "image", "prune", "--force"],
                    [*base, "builder", "prune", "--force", "--filter", "until=72h"]]
    else:
        commands = [[*base, "system", "prune", "--force"], [*base, "volume", "prune", "--force"],
                    [*base, "builder", "prune", "--all", "--force"]]
    return [" ".join(argv[3:]) for argv in commands if not _ok(docker(argv, 600))]
