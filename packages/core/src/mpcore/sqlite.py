"""Serialized SQLite WAL connection lifecycle and startup migrations."""

from __future__ import annotations

import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from mpcore.fs import file_lock

T = TypeVar("T")
_MIGRATIONS_DDL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version INTEGER PRIMARY KEY, "
    "name TEXT NOT NULL, "
    "applied_at_ms INTEGER NOT NULL)"
)


@dataclass(frozen=True)
class Migration:
    """Ordered schema migration applied once per database version."""

    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None] | str


def _now_ms() -> int:
    return int(time.time() * 1000)


def _split_sql_statements(sql_text: str) -> list[str]:
    """Split a SQL script into executable statements using sqlite3.complete_statement."""
    statements: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    idx = 0
    length = len(sql_text)

    while idx < length:
        ch = sql_text[idx]
        nxt = sql_text[idx + 1] if idx + 1 < length else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            idx += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                idx += 2
                continue
            idx += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    idx += 2
                    continue
                in_single = False
            idx += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"':
                if nxt == '"':
                    buf.append(nxt)
                    idx += 2
                    continue
                in_double = False
            idx += 1
            continue

        if ch == "-" and nxt == "-":
            buf.append(ch)
            buf.append(nxt)
            in_line_comment = True
            idx += 2
            continue

        if ch == "/" and nxt == "*":
            buf.append(ch)
            buf.append(nxt)
            in_block_comment = True
            idx += 2
            continue

        if ch == "'":
            buf.append(ch)
            in_single = True
            idx += 1
            continue

        if ch == '"':
            buf.append(ch)
            in_double = True
            idx += 1
            continue

        buf.append(ch)
        if ch == ";":
            candidate = "".join(buf)
            if sqlite3.complete_statement(candidate):
                stmt = candidate.strip()
                if stmt:
                    statements.append(stmt)
                buf = []
        idx += 1

    remainder = "".join(buf).strip()
    if remainder:
        statements.append(remainder)
    return statements


@contextmanager
def open_readonly(path: Path, *, row_factory: Any = None, timeout: float = 2.0) -> Iterator[sqlite3.Connection]:
    """Open an existing regular SQLite migration source without creating journals or running migrations.

    Use only with offline, rollback-journal sources. The no-lock URI refuses WAL
    databases instead of creating sidecars or skipping uncheckpointed transactions.
    """
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("SQLite source must be a regular file.")
    uri = path.absolute().as_uri() + "?mode=ro&nolock=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as connection:
        connection.row_factory = row_factory
        yield connection


class SqliteStore:
    """Thread-safe local SQLite WAL store with startup migrations and serialized access."""

    def __init__(
        self,
        path: Path | str,
        migrations: Sequence[Migration] = (),
        *,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self._path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            if str(self._path) != ":memory:":
                init_lock = self._path.parent / f".{self._path.name}.init.lock"
                with file_lock(init_lock):
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA synchronous=NORMAL")
                    self._conn.execute("PRAGMA foreign_keys=ON")
                    self._apply_migrations(migrations)
            else:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA foreign_keys=ON")
                self._apply_migrations(migrations)
        except BaseException:
            self.close()
            raise

    def _ensure_open(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed SqliteStore.")

    def _apply_migrations(self, migrations: Sequence[Migration]) -> None:
        ordered = sorted(migrations, key=lambda m: m.version)
        versions = [m.version for m in ordered]
        if len(versions) != len(set(versions)):
            raise ValueError("Duplicate migration version numbers are not allowed.")

        def _migrate_tx(conn: sqlite3.Connection) -> None:
            conn.execute(_MIGRATIONS_DDL)
            applied = {
                int(row[0])
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for migration in ordered:
                if migration.version in applied:
                    continue
                if isinstance(migration.apply, str):
                    self._run_sql_script_in_tx(conn, migration.apply)
                else:
                    migration.apply(conn)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at_ms) VALUES (?, ?, ?)",
                    (migration.version, migration.name, _now_ms()),
                )

        self.transaction(_migrate_tx)

    def _run_sql_script_in_tx(self, conn: sqlite3.Connection, sql_text: str) -> None:
        for stmt in _split_sql_statements(sql_text):
            conn.execute(stmt)

    def transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute fn inside a serialized BEGIN IMMEDIATE transaction."""
        with self._lock:
            self._ensure_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
                self._conn.execute("COMMIT")
                return result
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a read-only callback on the serialized connection."""
        with self._lock:
            self._ensure_open()
            return fn(self._conn)

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()
