"""Cutover import for the existing knowledge vault: index it in place and reuse legacy vectors.

The vault itself is not copied: ``bundle_settings.knowledge.vault_dir`` points at the existing
vault root. This command builds the rewrite's derived indexes (notes, memory events) and loads
vectors from the vault's ``.kb-sync/vec-snapshots`` and, optionally, from the legacy index
database (opened read-only) so existing chunks need no re-embedding.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sqlite3
import sys

from mpknowledge.services import KnowledgeServices
from mpknowledge.settings import KnowledgeSettings


def import_legacy_embeddings(services: KnowledgeServices, legacy_index: Path) -> int:
    """Copy ``embeddings`` rows (chunk hash, embed tag, dim, vector) from a legacy index database."""
    conn = sqlite3.connect(f"file:{legacy_index}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT chunk_hash, embed_tag, dim, vec FROM embeddings").fetchall()
    finally:
        conn.close()
    return services.import_embeddings(rows)


def import_legacy_exclusions(services: KnowledgeServices, legacy_index: Path) -> int:
    """Copy ``rag_source_exclusions`` rows (doc_type, source_id) from a legacy index database."""
    conn = sqlite3.connect(f"file:{legacy_index}?mode=ro", uri=True)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rag_source_exclusions'",
        ).fetchone()
        if not has_table:
            return 0
        rows = conn.execute("SELECT doc_type, source_id FROM rag_source_exclusions").fetchall()
    finally:
        conn.close()
    return services.import_rag_source_exclusions(rows)


def import_vault(vault_dir: Path, state_dir: Path, *, legacy_index: Path | None = None) -> dict[str, int]:
    """Index the vault in place and import reusable vectors and exclusions; return counts."""
    if not (vault_dir / "Vault").is_dir():
        raise FileNotFoundError(f"No Vault directory under {vault_dir}")
    services = KnowledgeServices.build(KnowledgeSettings(vault_dir=vault_dir), state_dir=state_dir, cache_dir=state_dir)
    try:
        counts = dict(services.refresh())
        counts["memory_events"] = len(services.memory.events())
        counts["snapshot_vectors"] = services.import_vector_snapshots()
        if legacy_index is not None:
            counts["legacy_vectors"] = import_legacy_embeddings(services, legacy_index)
            counts["legacy_exclusions"] = import_legacy_exclusions(services, legacy_index)
        return counts
    finally:
        services.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: ``python -m mpknowledge.migrate --vault-dir <dir> --state-dir <dir> [--legacy-index <db>]``."""
    parser = argparse.ArgumentParser(prog="mpknowledge.migrate", description=__doc__)
    parser.add_argument("--vault-dir", required=True, type=Path, help="Existing vault root (holds Vault/).")
    parser.add_argument("--state-dir", required=True, type=Path, help="Rewrite workspace state directory.")
    parser.add_argument("--legacy-index", type=Path, help="Legacy kb_index.sqlite to reuse vectors from.")
    args = parser.parse_args(argv)
    counts = import_vault(args.vault_dir.expanduser(), args.state_dir.expanduser(),
                          legacy_index=args.legacy_index.expanduser() if args.legacy_index else None)
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
