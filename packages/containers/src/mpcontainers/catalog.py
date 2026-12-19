"""Shipped Compose stacks and their product defaults; machine profiles opt in and override."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .specs import FileProjection, StackPolicy, StackSpec


@dataclass(frozen=True)
class CatalogEntry:
    """Product defaults for one Compose file shipped in this package."""

    name: str
    compose_file: str
    project_name: str
    policy: StackPolicy
    description: str
    requires_deploy_hook: bool = False
    health_url: str | None = None
    frontdoor_service: str | None = None
    default_file_projections: tuple[FileProjection, ...] = ()


# Order is the update order: shared upstreams first, consumers afterwards.
CATALOG: Final[tuple[CatalogEntry, ...]] = (
    CatalogEntry(
        "bifrost", "bifrost.compose.yaml", "mactrl-bifrost", "build",
        "Bifrost provider gateway with its PostgreSQL log store and housekeeper",
        default_file_projections=(
            FileProjection(
                source="asset:compose/bifrost-housekeeping.sh",
                target_rel="projected/bifrost/bifrost-housekeeping.sh",
                file_mode=0o755,
            ),
        ),
    ),
    CatalogEntry(
        "gateway", "gateway.compose.yaml", "mactrl-gateway", "build",
        "LLM gateway worker behind the stable frontdoor; replaced only through the drain-safe hook",
        requires_deploy_hook=True, health_url="http://127.0.0.1:9223/health",
        frontdoor_service="frontdoor",
    ),
    CatalogEntry(
        "search-rag", "search-rag.compose.yaml", "mactrl-search-rag", "build",
        "SearXNG behind the search, RAG, embedding and rerank bridge",
    ),
    CatalogEntry(
        "aistudio2api", "aistudio2api.compose.yaml", "mactrl-aistudio2api", "build",
        "AI Studio and Gemini web-session API bridges",
        default_file_projections=(
            FileProjection(
                source="asset:images/aistudio2api/init-env.sh",
                target_rel="projected/aistudio2api/init-env.sh",
                file_mode=0o755,
            ),
            FileProjection(
                source="asset:images/gemini-web2api/init-env.sh",
                target_rel="projected/gemini-web2api/init-env.sh",
                file_mode=0o755,
            ),
        ),
    ),
    CatalogEntry(
        "graphiti", "graphiti.compose.yaml", "mactrl-graphiti", "build",
        "Graphiti MCP server with embedded FalkorDB",
        default_file_projections=(
            FileProjection(
                source="asset:images/graphiti/config/config.yaml",
                target_rel="projected/graphiti/config/config.yaml",
                file_mode=0o644,
            ),
        ),
    ),
)
CATALOG_BY_NAME: Final[Mapping[str, CatalogEntry]] = {entry.name: entry for entry in CATALOG}
def default_assets_dir(module_file: Path | None = None) -> Path:
    """Real path of the package assets root (containing ``compose/`` and ``images/``)."""
    return default_compose_dir(module_file).parent


def default_compose_dir(module_file: Path | None = None) -> Path:
    """Real path of the shipped Compose directory for an explicit override, packaged wheel, or source checkout."""
    if module_file is None:
        env_dir = (os.environ.get("MACTRL_COMPOSE_DIR") or "").strip()
        if env_dir:
            explicit = Path(os.path.realpath(Path(env_dir).expanduser()))
            if (explicit / CATALOG[0].compose_file).is_file():
                return explicit
    package_dir = Path(os.path.realpath(module_file or __file__)).parent
    bundled = package_dir / "assets" / "compose"
    source = package_dir.parents[1] / "compose"
    for candidate in (bundled, source):
        if (candidate / CATALOG[0].compose_file).is_file():
            return Path(os.path.realpath(candidate))
    raise FileNotFoundError(
        f"No shipped Compose directory at {bundled} or {source}; set containers.compose_dir in the profile.")


def build_default_stack_catalog(
    compose_dir: Path,
    *,
    enabled: frozenset[str] = frozenset(),
    docker_context: str | None = None,
    overrides: Mapping[str, Mapping[str, object]] | None = None,
) -> list[StackSpec]:
    """Return one optional StackSpec per catalog entry, in update order, with opted-in stacks enabled."""
    if not isinstance(enabled, (frozenset, set)):
        raise TypeError("enabled must be a set or frozenset of catalog stack names.")
    unknown = sorted(set(enabled) - CATALOG_BY_NAME.keys())
    if unknown:
        raise ValueError(f"Unknown catalog stack name(s): {', '.join(unknown)}")
    extra = dict(overrides or {})
    unknown = sorted(extra.keys() - CATALOG_BY_NAME.keys())
    if unknown:
        raise ValueError(f"Overrides for unknown catalog stack name(s): {', '.join(unknown)}")
    base_dir = Path(compose_dir)
    specs = []
    for entry in CATALOG:
        fields: dict[str, object] = {
            "name": entry.name,
            "compose_file": base_dir / entry.compose_file,
            "project_name": entry.project_name,
            "docker_context": docker_context,
            "optional": True,
            "enabled": entry.name in enabled,
            "policy": entry.policy,
            "description": entry.description,
            "requires_deploy_hook": entry.requires_deploy_hook,
            "health_url": entry.health_url,
            "file_projections": list(entry.default_file_projections),
        }
        override = dict(extra.get(entry.name, {}))
        if "file_projections" in override:
            merged: dict[str, FileProjection] = {p.target_rel: p for p in entry.default_file_projections}
            for item in override.pop("file_projections") or ():  # type: ignore[union-attr]
                proj = item if isinstance(item, FileProjection) else FileProjection.model_validate(item)
                merged[proj.target_rel] = proj
            fields["file_projections"] = list(merged.values())
        fields.update(override)
        specs.append(StackSpec.model_validate(fields))
    return specs
