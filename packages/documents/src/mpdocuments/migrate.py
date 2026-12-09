"""CLI for one-shot migration of a legacy workspace ``tr.db`` into ``translation.sqlite3``."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys

from mpdocuments.translation import TranslationCacheStore


def migrate_legacy_db(legacy_db: Path | str, target: Path | str, *, dry_run: bool = False) -> dict[str, object]:
    """Copy rows from a legacy flat ``tr.db`` into a document-scoped ``translation.sqlite3`` non-destructively."""
    source = Path(legacy_db).expanduser()
    if not source.is_file():
        raise FileNotFoundError(f"Legacy translation database not found: {source}")
    destination = Path(target).expanduser()
    store = TranslationCacheStore(destination)
    try:
        count = store.import_legacy(source, dry_run=dry_run)
    finally:
        store.close()
    return {
        "ok": True,
        "legacy_db": str(source),
        "target": str(destination),
        "dry_run": dry_run,
        "rows": count,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``python -m mpdocuments.migrate``."""
    parser = argparse.ArgumentParser(
        prog="python -m mpdocuments.migrate",
        description="Import legacy workspace tr.db translation entries into translation.sqlite3.",
    )
    parser.add_argument("--legacy-db", required=True, help="Path to the read-only legacy tr.db file.")
    parser.add_argument("--target", required=True, help="Path to the target translation.sqlite3 database.")
    parser.add_argument("--dry-run", action="store_true", help="Count eligible rows without writing.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        report = migrate_legacy_db(args.legacy_db, args.target, dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
