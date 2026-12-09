"""Serialized SQLite WAL connection lifecycle, startup migrations, and generic CAS table."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict

from mpcore.fs import file_lock

T = TypeVar("T")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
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


class CasResult(BaseModel):
    """Outcome of a server-side compare-and-swap mutation."""

    model_config = ConfigDict(frozen=True)

    accepted: bool
    conflict: bool
    deduped: bool
    key: str
    rev: int
    value: Any


def _now_ms() -> int:
    return int(time.time() * 1000)


def _validate_identifier(name: str) -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQLite identifier: {name!r}")
    return name


def _require_strict_int(value: Any, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, not {type(value).__name__}.")
    return value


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


class CasTable:
    """Server-side compare-and-swap JSON table with monotonic millisecond revisions and op_id dedup."""

    def __init__(
        self,
        store: SqliteStore,
        table_name: str,
        *,
        op_dedup_limit: int = 1024,
    ) -> None:
        _require_strict_int(op_dedup_limit, name="op_dedup_limit")
        if op_dedup_limit < 0:
            raise ValueError("op_dedup_limit must be non-negative.")
        self._store = store
        self._table = _validate_identifier(table_name)
        self._ops_table = _validate_identifier(f"{self._table}_ops")
        self._op_dedup_limit = op_dedup_limit

        def _init_schema(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._table} ("
                "key TEXT PRIMARY KEY, "
                "rev INTEGER NOT NULL, "
                "value_json TEXT, "
                "deleted INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {self._ops_table} ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "key TEXT NOT NULL, "
                "op_kind TEXT NOT NULL, "
                "op_id TEXT NOT NULL, "
                "result_json TEXT NOT NULL, "
                "UNIQUE(key, op_kind, op_id))"
            )
            if self._op_dedup_limit == 0:
                conn.execute(f"DELETE FROM {self._ops_table}")

        self._store.transaction(_init_schema)

    def _lookup_op(
        self,
        conn: sqlite3.Connection,
        key: str,
        op_kind: str,
        op_id: str | None,
    ) -> CasResult | None:
        if not op_id or self._op_dedup_limit == 0:
            return None
        row = conn.execute(
            f"SELECT result_json FROM {self._ops_table} WHERE key = ? AND op_kind = ? AND op_id = ?",
            (key, op_kind, op_id),
        ).fetchone()
        if row is None:
            return None
        cached = json.loads(row["result_json"])
        cached["deduped"] = True
        return CasResult.model_validate(cached)

    def _record_op(
        self,
        conn: sqlite3.Connection,
        key: str,
        op_kind: str,
        op_id: str | None,
        result: CasResult,
    ) -> None:
        if self._op_dedup_limit == 0:
            conn.execute(f"DELETE FROM {self._ops_table}")
            return
        if not op_id:
            return
        conn.execute(
            f"INSERT OR IGNORE INTO {self._ops_table} (key, op_kind, op_id, result_json) VALUES (?, ?, ?, ?)",
            (key, op_kind, op_id, result.model_dump_json()),
        )
        conn.execute(
            f"DELETE FROM {self._ops_table} WHERE seq <= ("
            f"SELECT seq FROM {self._ops_table} ORDER BY seq DESC LIMIT 1 OFFSET ?)",
            (self._op_dedup_limit,),
        )

    def _load_row(self, conn: sqlite3.Connection, key: str) -> tuple[int, Any, bool] | None:
        row = conn.execute(
            f"SELECT rev, value_json, deleted FROM {self._table} WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        val = None if row["value_json"] is None else json.loads(row["value_json"])
        return int(row["rev"]), val, bool(row["deleted"])

    def get(self, key: str) -> tuple[int, Any] | None:
        """Return (rev, value) for a live key, or None when absent or deleted."""
        def _query(conn: sqlite3.Connection) -> tuple[int, Any] | None:
            found = self._load_row(conn, key)
            if found is None or found[2]:
                return None
            return found[0], found[1]

        return self._store.read(_query)

    def list_all(self) -> list[tuple[str, int, Any]]:
        """Return all live (key, rev, value) rows ordered by key."""
        def _query(conn: sqlite3.Connection) -> list[tuple[str, int, Any]]:
            rows = conn.execute(
                f"SELECT key, rev, value_json FROM {self._table} WHERE deleted = 0 ORDER BY key ASC"
            ).fetchall()
            return [
                (str(row["key"]), int(row["rev"]), json.loads(row["value_json"]))
                for row in rows
            ]

        return self._store.read(_query)

    def put_cas(
        self,
        key: str,
        value: Any,
        expected_rev: int | None,
        *,
        op_id: str | None = None,
        now_ms: int | None = None,
    ) -> CasResult:
        """Insert or update key only when on-disk revision matches expected_rev."""
        if expected_rev is not None:
            _require_strict_int(expected_rev, name="expected_rev")
        ts_ms = _now_ms() if now_ms is None else _require_strict_int(now_ms, name="now_ms")
        encoded = json.dumps(value)

        def _tx(conn: sqlite3.Connection) -> CasResult:
            prior_op = self._lookup_op(conn, key, "put", op_id)
            if prior_op is not None:
                return prior_op

            found = self._load_row(conn, key)
            live = found is not None and not found[2]
            current_rev = 0 if found is None else found[0]
            current_val = found[1] if live else None

            if expected_rev is None:
                if live:
                    return CasResult(
                        accepted=False,
                        conflict=True,
                        deduped=False,
                        key=key,
                        rev=current_rev,
                        value=current_val,
                    )
            else:
                if not live or current_rev != expected_rev:
                    return CasResult(
                        accepted=False,
                        conflict=True,
                        deduped=False,
                        key=key,
                        rev=current_rev if live else 0,
                        value=current_val,
                    )

            next_rev = max(ts_ms, current_rev + 1)
            conn.execute(
                f"INSERT INTO {self._table} (key, rev, value_json, deleted) VALUES (?, ?, ?, 0) "
                "ON CONFLICT(key) DO UPDATE SET rev = excluded.rev, value_json = excluded.value_json, deleted = 0",
                (key, next_rev, encoded),
            )
            result = CasResult(
                accepted=True,
                conflict=False,
                deduped=False,
                key=key,
                rev=next_rev,
                value=json.loads(encoded),
            )
            self._record_op(conn, key, "put", op_id, result)
            return result

        return self._store.transaction(_tx)

    def delete_cas(
        self,
        key: str,
        expected_rev: int,
        *,
        op_id: str | None = None,
    ) -> CasResult:
        """Delete a live key only when its revision equals expected_rev."""
        _require_strict_int(expected_rev, name="expected_rev")
        ts_ms = _now_ms()

        def _tx(conn: sqlite3.Connection) -> CasResult:
            prior_op = self._lookup_op(conn, key, "delete", op_id)
            if prior_op is not None:
                return prior_op

            found = self._load_row(conn, key)
            if found is None or found[2]:
                return CasResult(
                    accepted=False,
                    conflict=True,
                    deduped=False,
                    key=key,
                    rev=0,
                    value=None,
                )

            current_rev, current_val, _ = found
            if current_rev != expected_rev:
                return CasResult(
                    accepted=False,
                    conflict=True,
                    deduped=False,
                    key=key,
                    rev=current_rev,
                    value=current_val,
                )

            next_rev = max(ts_ms, current_rev + 1)
            conn.execute(
                f"UPDATE {self._table} SET rev = ?, value_json = NULL, deleted = 1 WHERE key = ?",
                (next_rev, key),
            )
            result = CasResult(
                accepted=True,
                conflict=False,
                deduped=False,
                key=key,
                rev=next_rev,
                value=None,
            )
            self._record_op(conn, key, "delete", op_id, result)
            return result

        return self._store.transaction(_tx)
