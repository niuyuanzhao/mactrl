"""Runnable CLI entrypoint for ``python -m mpsearchrag`` supporting ``--wrapper-manifest``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence

from .manifest import wrapper_manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mpsearchrag",
        description="Run the SearXNG-protocol RAG, embeddings, and listwise rerank bridge.",
    )
    parser.add_argument("--wrapper-manifest", action="store_true", help="Print schema_version 1 wrapper manifest JSON.")
    parser.add_argument("--host", default=os.environ.get("MPSEARCHRAG_HOST", "127.0.0.1"), help="Bind host.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MPSEARCHRAG_PORT", "8088")), help="Bind TCP port.")
    parser.add_argument("--log-level", default="info", choices=("critical", "error", "warning", "info", "debug"))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Handle ``--wrapper-manifest`` or start the Uvicorn ASGI server."""
    args = _build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.wrapper_manifest:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    import uvicorn

    from .server import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
