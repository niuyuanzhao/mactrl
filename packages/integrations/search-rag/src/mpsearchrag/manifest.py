"""Pure-data standalone wrapper manifest for ``mpsearchrag`` (SearXNG RAG / grounding / rerank bridge).

Nothing in this module performs I/O or imports external packages beyond ``mpcore``.
``wrapper_manifest()`` returns a JSON-serializable schema_version 1 dictionary so
``mpsearchrag`` plugs into any generic wrapper via ``python -m mpsearchrag --wrapper-manifest``.
"""

from __future__ import annotations

from typing import Any

from mpcore.plugin_manifest import build_wrapper_manifest


def wrapper_manifest() -> dict[str, Any]:
    """Return ``mpsearchrag``'s declarative standalone wrapper manifest (schema_version: 1)."""
    return build_wrapper_manifest(
        name="searchrag",
        package="mpsearchrag",
        description="SearXNG-protocol bridge: grounded search, RAG chunking/embeddings, and listwise rerank.",
        binary="searxng-rag",
        module="mpsearchrag",
        cli_commands=(
            {
                "name": "searchrag",
                "entrypoint": "mpsearchrag.__main__:main",
                "usage": "searxng-rag [--wrapper-manifest] [--host HOST] [--port PORT]",
            },
        ),
        wrapper_commands={
            "searchrag": {
                "argv": ["searxng-rag"],
                "when_installed": "searxng-rag",
                "description": "SearXNG RAG and rerank bridge",
            },
        },
        requires={
            "brew_casks": ["orbstack"],
            "python": ["searxng-rag>=0.1.0"],
        },
        extra={
            "endpoints": [
                "/search",
                "/healthz",
                "/search/status",
                "/v1/embeddings",
                "/v1/rerank",
                "/v1/models",
            ],
        },
    )
