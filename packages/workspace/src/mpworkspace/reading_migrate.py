"""Cutover importer: legacy reading state (``read_pos``, ``read_ptr``, ``preview_open``) into reading.sqlite3.

The legacy database is opened read-only. Every write is timestamp-aware: a legacy row replaces a
rewrite row only when it is strictly newer, so newer rewrite state survives and a second run imports
nothing. Legacy relative keys are canonicalized against the configured document root exactly as the
running service canonicalizes request paths, so run the import with the root the legacy server used.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mpcore.sqlite import SqliteStore
from mpworkspace.config import WorkspaceConfig
from mpworkspace.reading import (
    _OPEN_LIMIT,
    CONTENT_KEY_PREFIX,
    READING_DB_NAME,
    READING_MIGRATIONS,
    _encode_position,
    _tab_id,
    canonical_path,
    open_reading_store,
)

_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class _Rollback(Exception):
    """Carry dry-run counts out of a transaction that must not commit."""

    def __init__(self, counts: dict[str, Any]) -> None:
        super().__init__("dry run")
        self.counts = counts


def _tally(rows: int) -> dict[str, int]:
    return {"rows": rows, "imported": 0, "unchanged": 0, "skipped": 0}


def _stamp(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _read_legacy(legacy_db: Path) -> dict[str, Any]:
    """Read the three legacy tables through a read-only URI connection; absent tables read as empty."""
    conn = sqlite3.connect(f"{legacy_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        positions: list[tuple] = []
        if "read_pos" in tables:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(read_pos)")}
            digest = "h" if "h" in columns else "NULL"
            positions = conn.execute(f"SELECT rel, v, t, {digest} FROM read_pos ORDER BY t, rel").fetchall()
        pointer = None
        if "read_ptr" in tables:
            pointer = conn.execute("SELECT v, t FROM read_ptr WHERE k = 'last'").fetchone()
        tabs: list[tuple] = []
        if "preview_open" in tables:
            tabs = conn.execute(
                "SELECT rel, name, ord, rev, closed, opened_at, updated_at FROM preview_open ORDER BY ord, opened_at"
            ).fetchall()
        list_rev = None
        migrated_ptr = False
        if "preview_open_meta" in tables:
            list_rev = conn.execute("SELECT v FROM preview_open_meta WHERE k = 'rev'").fetchone()
            migrated_ptr = conn.execute("SELECT 1 FROM preview_open_meta WHERE k = 'migrated_ptr'").fetchone() is not None
    finally:
        conn.close()
    try:
        legacy_rev = int(list_rev[0]) if list_rev is not None else 0
    except (TypeError, ValueError):
        legacy_rev = 0
    return {
        "positions": positions,
        "pointer": pointer,
        "tabs": tabs,
        "list_rev": max(legacy_rev, 0),
        "migrated_ptr": migrated_ptr,
    }


def _key(root: Path, rel: Any) -> str | None:
    try:
        return canonical_path(root, rel, abs_flag=False, allow_abs=True)[1]
    except ValueError:
        return None


def _position(root: Path, row: tuple) -> tuple[str, str, str, int] | None:
    """Map one read_pos row to (path key, storage key, encoded position, t), or None when unusable."""
    rel, value, t, digest = row
    key, stamp = _key(root, rel), _stamp(t)
    if key is None or stamp is None or not isinstance(value, str):
        return None
    try:
        encoded = _encode_position(json.loads(value))
    except ValueError:
        return None
    doc_key = f"{CONTENT_KEY_PREFIX}{digest}" if isinstance(digest, str) and _SHA256_HEX.fullmatch(digest) else key
    return key, doc_key, encoded, stamp


def _import_positions(conn: sqlite3.Connection, root: Path, rows: list[tuple], tally: dict[str, int]) -> list[int]:
    mapped = [_position(root, row) for row in rows]
    links: dict[str, int] = {}
    positions: dict[str, int] = {}
    for index, entry in enumerate(mapped):
        if entry is None:
            tally["skipped"] += 1
            continue
        key, doc_key, _, t = entry
        for winners, name in ((links, key), (positions, doc_key)):
            best = winners.get(name)
            if best is None or t > mapped[best][3]:
                winners[name] = index
    written: set[int] = set()
    stamps = []
    for doc_key, index in positions.items():
        _, _, encoded, t = mapped[index]
        changed = conn.execute(
            """
            INSERT INTO reading_progress(doc_key, pos, t, ver) VALUES (?, ?, ?, NULL)
            ON CONFLICT(doc_key) DO UPDATE SET pos = excluded.pos, t = excluded.t, ver = NULL
            WHERE excluded.t > reading_progress.t
            """,
            (doc_key, encoded, t),
        ).rowcount
        if changed:
            written.add(index)
            stamps.append(t)
    for key, index in links.items():
        _, doc_key, _, t = mapped[index]
        changed = conn.execute(
            """
            INSERT INTO reading_doc_link(rel, doc_key, t) VALUES (?, ?, ?)
            ON CONFLICT(rel) DO UPDATE SET doc_key = excluded.doc_key, t = excluded.t
            WHERE excluded.t > reading_doc_link.t
            """,
            (key, doc_key, t),
        ).rowcount
        if changed:
            written.add(index)
            stamps.append(t)
    tally["imported"] += len(written)
    tally["unchanged"] += sum(entry is not None for entry in mapped) - len(written)
    return stamps


def _import_pointer(conn: sqlite3.Connection, root: Path, row: tuple | None, tally: dict[str, int]) -> list[int]:
    if row is None:
        return []
    value, t = row
    try:
        pointer = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        pointer = None
    key = _key(root, pointer.get("rel")) if isinstance(pointer, dict) else None
    stamp = _stamp(t)
    if key is None or stamp is None:
        tally["skipped"] += 1
        return []
    name = pointer.get("name")
    changed = conn.execute(
        """
        INSERT INTO reading_pointer(singleton, rel, name, t) VALUES (1, ?, ?, ?)
        ON CONFLICT(singleton) DO UPDATE SET rel = excluded.rel, name = excluded.name, t = excluded.t
        WHERE excluded.t > reading_pointer.t
        """,
        (key, name if isinstance(name, str) and name else key, stamp),
    ).rowcount
    tally["imported" if changed else "unchanged"] += 1
    return [stamp] if changed else []


def _linked_doc_key(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT doc_key FROM reading_doc_link WHERE rel = ?", (key,)).fetchone()
    return row["doc_key"] if row is not None else key


def _seed_tab_from_pointer(
    conn: sqlite3.Connection, root: Path, pointer_row: tuple | None, tally: dict[str, int],
) -> list[int]:
    """Mirror legacy _preview_open_migrate(): seed preview_open from read_ptr once when unmigrated."""
    if pointer_row is None:
        return []
    if conn.execute("SELECT 1 FROM preview_open LIMIT 1").fetchone() is not None:
        return []
    value, t = pointer_row
    try:
        pointer = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return []
    if not isinstance(pointer, dict):
        return []
    try:
        path, key, is_abs = canonical_path(root, pointer.get("rel"), abs_flag=False, allow_abs=True)
    except ValueError:
        return []
    if not path.is_file():
        return []
    stamp = _stamp(t) or (int(os.path.getmtime(path) * 1000) if path.exists() else 1)
    name = pointer.get("name")
    label = name if isinstance(name, str) and name else os.path.basename(str(path))
    doc_key = _linked_doc_key(conn, key)
    conn.execute(
        """
        INSERT INTO preview_open(id, rel, doc_key, name, is_abs, rev, ord, opened_at, updated_at, closed)
        VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?, 0)
        """,
        (_tab_id(key), key, doc_key, label, int(is_abs), stamp, stamp),
    )
    conn.execute("UPDATE preview_open_meta SET rev = max(rev, 1) WHERE singleton = 1")
    tally["imported"] += 1
    return [stamp]


def _import_tabs(
    conn: sqlite3.Connection, root: Path, rows: list[tuple], list_rev: int, tally: dict[str, int],
) -> list[int]:
    stamps = []
    for rel, name, order, rev, closed, opened_at, updated_at in rows:
        key = _key(root, rel)
        opened, updated = _stamp(opened_at), _stamp(updated_at)
        if key is None or opened is None or updated is None or type(order) is not int or _stamp(rev) is None:
            tally["skipped"] += 1
            continue
        is_closed = 1 if closed else 0
        doc_key = _linked_doc_key(conn, key)
        current = conn.execute(
            "SELECT closed, updated_at, doc_key FROM preview_open WHERE rel = ?", (key,),
        ).fetchone()
        if current is not None and updated <= current["updated_at"]:
            if current["doc_key"] != doc_key and current["doc_key"] == key:
                conn.execute("UPDATE preview_open SET doc_key = ? WHERE rel = ?", (doc_key, key))
            tally["unchanged"] += 1
            continue
        reopens = not is_closed and (current is None or current["closed"])
        if reopens and conn.execute("SELECT count(*) FROM preview_open WHERE closed = 0").fetchone()[0] >= _OPEN_LIMIT:
            tally["skipped"] += 1
            continue
        label = name if isinstance(name, str) else os.path.basename(key)
        conn.execute(
            """
            INSERT INTO preview_open(id, rel, doc_key, name, is_abs, rev, ord, opened_at, updated_at, closed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rel) DO UPDATE SET doc_key = excluded.doc_key, name = excluded.name,
                is_abs = excluded.is_abs, rev = max(preview_open.rev + 1, excluded.rev), ord = excluded.ord,
                opened_at = excluded.opened_at, updated_at = excluded.updated_at, closed = excluded.closed
            """,
            (_tab_id(key), key, doc_key, label, int(key.startswith("abs:")), rev, order, opened, updated, is_closed),
        )
        tally["imported"] += 1
        stamps.append(updated)
    if stamps:
        conn.execute("UPDATE preview_open_meta SET rev = max(rev, ?) + 1 WHERE singleton = 1", (list_rev,))
    return stamps


def _import(conn: sqlite3.Connection, root: Path, legacy: dict[str, Any]) -> dict[str, Any]:
    counts = {
        "read_pos": _tally(len(legacy["positions"])),
        "read_ptr": _tally(int(legacy["pointer"] is not None)),
        "preview_open": _tally(len(legacy["tabs"])),
    }
    stamps = _import_positions(conn, root, legacy["positions"], counts["read_pos"])
    stamps += _import_pointer(conn, root, legacy["pointer"], counts["read_ptr"])
    stamps += _import_tabs(conn, root, legacy["tabs"], legacy["list_rev"], counts["preview_open"])
    if not legacy["tabs"] and not legacy.get("migrated_ptr", False):
        stamps += _seed_tab_from_pointer(conn, root, legacy["pointer"], counts["preview_open"])
    if stamps:
        # Later server writes must stay strictly newer than every imported timestamp.
        conn.execute("UPDATE preview_open_meta SET last_ms = max(last_ms, ?) WHERE singleton = 1", (max(stamps),))
    return counts


def migrate_legacy_reading(legacy_db: Path, config: WorkspaceConfig, *, dry_run: bool = False) -> dict[str, Any]:
    """Import legacy reading positions, the last-opened pointer and preview tabs; return per-table counts.

    Each table reports ``rows`` read, ``imported`` (rows that changed rewrite state), ``unchanged`` (the
    rewrite already holds equal or newer state) and ``skipped`` (unresolvable or malformed rows). A dry
    run computes the same counts inside a rolled-back transaction and creates no database file.
    """
    legacy = _read_legacy(legacy_db)
    root = config.docs_root.resolve()
    existing = (config.state_dir / READING_DB_NAME).exists()
    store = SqliteStore(":memory:", READING_MIGRATIONS) if dry_run and not existing else open_reading_store(
        config.state_dir,
    )
    try:
        if not dry_run:
            counts = store.transaction(lambda conn: _import(conn, root, legacy))
        else:

            def rehearse(conn: sqlite3.Connection) -> None:
                raise _Rollback(_import(conn, root, legacy))

            try:
                store.transaction(rehearse)
            except _Rollback as rollback:
                counts = rollback.counts
    finally:
        store.close()
    return {"dry_run": dry_run, **counts}


def main(argv: Sequence[str] | None = None) -> int:
    """Run the import from the command line, print the counts as JSON, and return the exit status."""
    parser = argparse.ArgumentParser(
        prog="mpworkspace migrate-reading",
        description="Import legacy reading positions, the last-opened pointer and preview tabs.",
    )
    parser.add_argument("--legacy-db", type=Path, required=True, help="Legacy tr.db (opened read-only).")
    parser.add_argument("--docs-root", type=Path, required=True, help="Document root the legacy server used.")
    parser.add_argument("--state-dir", type=Path, required=True, help="Workspace state directory.")
    parser.add_argument("--cache-dir", type=Path, required=True, help="Workspace cache directory.")
    parser.add_argument("--dry-run", action="store_true", help="Report counts without writing.")
    args = parser.parse_args(argv)
    if not args.legacy_db.is_file():
        sys.stderr.write(f"migrate-reading: legacy database not found: {args.legacy_db}\n")
        return 2
    config = WorkspaceConfig(docs_root=args.docs_root, state_dir=args.state_dir, cache_dir=args.cache_dir)
    try:
        counts = migrate_legacy_reading(args.legacy_db, config, dry_run=args.dry_run)
    except sqlite3.Error as exc:
        sys.stderr.write(f"migrate-reading: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(counts, sort_keys=True) + "\n")
    return 0
