"""Pure-data standalone wrapper manifest for ``mpsearchrag`` (SearXNG RAG / grounding / rerank bridge).

Nothing in this module performs I/O or imports external packages beyond ``mpcore``.
``wrapper_manifest()`` returns a JSON-serializable schema_version 1 dictionary so
``mpsearchrag`` plugs into any generic wrapper via ``python -m mpsearchrag --wrapper-manifest``.
"""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import load_packaged_plugin_yaml, project_wrapper_manifest

_WRAPPER_EXTRAS: dict[str, Any] = {
    "name": "searchrag",
    "description": "SearXNG-protocol bridge: grounded search, RAG chunking/embeddings, and listwise rerank.",
    "cli_commands": {
        "searchrag": {
            "usage": "searxng-rag [--wrapper-manifest] [--host HOST] [--port PORT]",
        },
    },
    "requires": {"python": ["searxng-rag>=0.1.0"]},
    "endpoints": [
        "/search",
        "/healthz",
        "/search/status",
        "/v1/embeddings",
        "/v1/rerank",
        "/v1/models",
    ],
}


def wrapper_manifest() -> dict[str, Any]:
    """Return ``mpsearchrag``'s declarative standalone wrapper manifest projected from v2 YAML."""
    return project_wrapper_manifest(load_packaged_plugin_yaml("mpsearchrag"), extras=_WRAPPER_EXTRAS)
