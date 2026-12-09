"""``bundle_settings.knowledge``: vault location and the retrieval services the RAG engine calls."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

BUNDLE_NAME = "knowledge"


class KnowledgeSettings(BaseModel):
    """Vault root and service endpoints; an empty endpoint disables that retrieval stage visibly."""

    model_config = ConfigDict(extra="forbid")

    vault_dir: Path | None = None
    embed_url: str = ""
    embed_backend: Literal["auto", "bifrost"] = "auto"
    fallback_embed_url: str = ""
    fallback_embed_model: str = "gemini/gemini-embedding-2"
    rerank_url: str = ""
    graphiti_url: str = ""
    graphiti_group_id: str = "main"
    embed_timeout_s: float = Field(default=15.0, gt=0, le=120, allow_inf_nan=False)
    rerank_timeout_s: float = Field(default=6.0, gt=0, le=60, allow_inf_nan=False)
    graphiti_timeout_s: float = Field(default=3.0, gt=0, le=60, allow_inf_nan=False)


def load_knowledge_settings(config: Any) -> KnowledgeSettings:
    """Validate ``bundle_settings.knowledge`` from a workspace configuration object."""
    raw = (getattr(config, "bundle_settings", None) or {}).get(BUNDLE_NAME, {})
    return KnowledgeSettings.model_validate(dict(raw or {}))


def resolve_vault_dir(settings: KnowledgeSettings, state_dir: Path) -> Path:
    """Return the vault root (holding ``Vault/`` and ``.kb-sync/``); default under the state dir."""
    return (settings.vault_dir or state_dir / "knowledge-vault").expanduser()
