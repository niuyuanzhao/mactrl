"""PostgreSQL persistence for content-free performance records in the ``ucp_perf`` schema.

Writes and reads the established ``ucp_perf.records_v1`` / ``ucp_perf.state_v1``
layout through any PEP-249 connection factory (``psycopg`` 3, ``psycopg2`` or a
test double). Schema migration only adds missing objects, never drops or renames
columns, and never blocks startup: an unreachable database degrades to
``schema_status() == "unavailable"`` and is retried by ``PerfMaintenance``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

from mpcore.credentials import CredentialBroker, SecretRef

from .hygiene import PeriodicJob
from .telemetry import PerfEvent

VERSION = 1
WINDOWS: Mapping[str, int] = {"1h": 3600, "24h": 86400, "7d": 604800}
KINDS = frozenset({"request", "attempt"})
STATUSES = frozenset({"success", "error", "cancelled", "partial"})
GROUP_FIELDS = ("channel", "route", "candidate", "model")
FILTER_FIELDS = frozenset((*GROUP_FIELDS, "role"))
METRICS = ("total_ms", "first_content_ms", "first_text_ms", "output_tps")
MAX_ROWS = 100
MAX_GROUPS = 100
RETENTION_DAYS = 8.0
PRUNE_INTERVAL_S = 60.0
PRUNE_CATCHUP_INTERVAL_S = 1.0
PRUNE_BATCH = 2000

_REQUIRED = ("v", "id", "request_id", "kind", "at", "status")
_LABEL_FIELDS = ("path", "route", "channel", "candidate", "model", "effort", "role", "mode", "transport")
_INT_FIELDS: Mapping[str, tuple[int, int]] = {
    "http_status": (100, 599), "attempt_no": (1, 2**31 - 1), "attempts": (0, 2**31 - 1),
    "failures": (0, 2**31 - 1), "output_tokens": (0, 2**63 - 1),
}
_FLOAT_FIELDS = ("total_ms", "headers_ms", "first_content_ms", "first_text_ms", "last_content_ms",
                 "terminal_ms", "output_tps")
_BOOL_FIELDS = ("client_stream", "upstream_stream")
COLUMNS: tuple[str, ...] = (*_REQUIRED, *_LABEL_FIELDS, *_INT_FIELDS, *_FLOAT_FIELDS, *_BOOL_FIELDS)
_COLUMN_TYPES: Mapping[str, str] = {
    "v": "smallint", "id": "text", "request_id": "text", "kind": "text", "at": "timestamptz",
    "status": "text", **{name: "text" for name in _LABEL_FIELDS}, "http_status": "smallint",
    "attempt_no": "integer", "attempts": "integer", "failures": "integer", "output_tokens": "bigint",
    **{name: "double precision" for name in _FLOAT_FIELDS}, **{name: "boolean" for name in _BOOL_FIELDS},
}
_ID = re.compile(r"[0-9a-fA-F]{32}")
_ATTEMPT_ID = re.compile(r"([0-9a-fA-F]{32}):([1-9][0-9]{0,9})")
_LABEL = re.compile(r"[A-Za-z0-9_./:@+(),=~-]{1,192}")

_RECORDS = "ucp_perf.records_v1"
_STATE = "ucp_perf.state_v1"
_ADVISORY_KEY = (1970883440, 1)
_CREATE_TABLES = (
    "CREATE SCHEMA IF NOT EXISTS ucp_perf",
    f"""CREATE TABLE IF NOT EXISTS {_RECORDS} (
    v smallint NOT NULL CHECK (v = 1),
    id text NOT NULL,
    request_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('request', 'attempt')),
    at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('success', 'error', 'cancelled', 'partial')),
    path text, route text, channel text, candidate text, model text,
    effort text, role text, mode text, transport text,
    http_status smallint, attempt_no integer, attempts integer, failures integer,
    output_tokens bigint,
    total_ms double precision, headers_ms double precision, first_content_ms double precision,
    first_text_ms double precision, last_content_ms double precision, terminal_ms double precision,
    output_tps double precision, client_stream boolean, upstream_stream boolean,
    PRIMARY KEY (kind, id)
)""",
    f"""CREATE TABLE IF NOT EXISTS {_STATE} (
    singleton boolean PRIMARY KEY CHECK (singleton), recording_since timestamptz NOT NULL
)""",
)
_INDEXES: Mapping[str, str] = {
    "perf_v1_window": f"CREATE INDEX IF NOT EXISTS perf_v1_window ON {_RECORDS} (kind, at DESC, id DESC)",
    "perf_v1_request": f"CREATE INDEX IF NOT EXISTS perf_v1_request ON {_RECORDS} (request_id, kind, at DESC, id DESC)",
    "perf_v1_expiry": f"CREATE INDEX IF NOT EXISTS perf_v1_expiry ON {_RECORDS} (at, id, kind)",
}
_STATE_UPSERT = f"""
INSERT INTO {_STATE} AS current_state (singleton, recording_since)
SELECT TRUE, %s WHERE NOT EXISTS (SELECT 1 FROM {_STATE} WHERE recording_since <= %s)
ON CONFLICT (singleton) DO UPDATE SET recording_since = EXCLUDED.recording_since
WHERE EXCLUDED.recording_since < current_state.recording_since
""".strip()
_PRUNE_AGE = f"""
WITH expired AS (
    SELECT kind, id FROM {_RECORDS} WHERE at < %s
    ORDER BY at, id, kind LIMIT %s FOR UPDATE SKIP LOCKED
)
DELETE FROM {_RECORDS} AS r USING expired AS e WHERE r.kind = e.kind AND r.id = e.id
""".strip()
_PRUNE_OVERFLOW = f"""
WITH overflow AS (
    SELECT kind, id FROM {_RECORDS}
    ORDER BY at DESC, id DESC OFFSET %s LIMIT %s FOR UPDATE SKIP LOCKED
)
DELETE FROM {_RECORDS} AS r USING overflow AS o WHERE r.kind = o.kind AND r.id = o.id
""".strip()
_GROUP_SQL = ", ".join(GROUP_FIELDS)
_METRIC_SQL = ", ".join(
    f"COUNT({m}), percentile_cont(ARRAY[0.5, 0.9, 0.95]) WITHIN GROUP (ORDER BY {m})" for m in METRICS
)
_MISSING_TABLE_CODES = frozenset({"42P01", "3F000"})
_LOGGER = logging.getLogger(__name__)


def _label(value: Any) -> bool:
    return type(value) is str and _LABEL.fullmatch(value) is not None


def _hex_id(value: Any) -> bool:
    return type(value) is str and _ID.fullmatch(value) is not None


def _instant(epoch: Any) -> dt.datetime | None:
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or not math.isfinite(epoch):
        return None
    try:
        return dt.datetime.fromtimestamp(float(epoch), tz=dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def legacy_perf_row(event: PerfEvent) -> dict[str, Any] | None:
    """Map one PerfEvent onto a ``records_v1`` row; invalid optional values become unknown (omitted).

    Request rows use the request ID as their key. Attempt rows use
    ``<request_id>:<attempt_no>`` when the attempt number is known, else the
    32-hex event ID. Returns None when a required field cannot be represented.
    """
    if not isinstance(event, PerfEvent) or event.kind not in KINDS or event.status not in STATUSES:
        return None
    at = _instant(event.recorded_at)
    if not _hex_id(event.request_id) or at is None:
        return None
    rid = event.request_id.lower()
    if event.kind == "request":
        key = rid
    elif event.attempt_no is not None and 1 <= event.attempt_no <= 2**31 - 1:
        key = f"{rid}:{event.attempt_no}"
        if not _ATTEMPT_ID.fullmatch(key):
            return None
    elif _hex_id(event.event_id) and event.event_id.lower() != rid:
        key = event.event_id.lower()
    else:
        return None
    row: dict[str, Any] = {"v": VERSION, "id": key, "request_id": rid, "kind": event.kind, "at": at,
                           "status": event.status}
    for name in _LABEL_FIELDS:
        value = getattr(event, name)
        if _label(value):
            row[name] = value
    source = {name: getattr(event, name) for name in _INT_FIELDS}
    for name, (lo, hi) in _INT_FIELDS.items():
        value = source[name]
        if type(value) is int and lo <= value <= hi:
            row[name] = value
    floats = {name: getattr(event, name) for name in _FLOAT_FIELDS if name != "output_tps"}
    floats["output_tps"] = event.proxy_observed_tps
    for name, value in floats.items():
        if type(value) in (int, float) and 0 <= value <= 1e15:
            row[name] = float(value)
    for name in _BOOL_FIELDS:
        value = getattr(event, name)
        if type(value) is bool:
            row[name] = value
    return row


def postgres_connect_factory(
    broker: CredentialBroker, dsn_ref: SecretRef, *, connect_timeout: int = 5,
    statement_timeout_ms: int = 3_000, lock_timeout_ms: int | None = None, keepalives: bool = False,
) -> Callable[[], Any]:
    """Return a psycopg 3 connection factory for a brokered DSN without storing or logging the DSN.

    The secret is resolved on every connect so rotation needs no restart. A
    failure raises RuntimeError naming only the reference and exception type.
    """
    if connect_timeout <= 0 or statement_timeout_ms <= 0 or (lock_timeout_ms is not None and lock_timeout_ms <= 0):
        raise ValueError("PostgreSQL timeouts must be positive.")
    options = f"-c statement_timeout={statement_timeout_ms}"
    if lock_timeout_ms is not None:
        options += f" -c lock_timeout={lock_timeout_ms}"
    extra: dict[str, Any] = (
        {"keepalives": 1, "keepalives_idle": 5, "keepalives_interval": 2, "keepalives_count": 2}
        if keepalives else {}
    )

    def connect() -> Any:
        try:
            psycopg_mod = importlib.import_module("psycopg")
        except ImportError as exc:
            raise RuntimeError("psycopg is required for PostgreSQL telemetry; install mpgateway[postgres].") from exc
        secret = broker.resolve(dsn_ref)
        if secret is None:
            raise PermissionError(f"PostgreSQL DSN reference {dsn_ref.name!r} is unavailable.")
        err_type: str | None = None
        try:
            return psycopg_mod.connect(secret.reveal(), connect_timeout=connect_timeout, options=options, **extra)
        except Exception as exc:
            err_type = type(exc).__name__
        raise RuntimeError(f"PostgreSQL connection failed for ref {dsn_ref.name!r} ({err_type}).")

    return connect


def _quiet(resource: Any, method: str) -> None:
    fn = getattr(resource, method, None)
    if callable(fn):
        try:
            fn()
        except Exception as exc:
            _LOGGER.debug("Database %s failed: %s", method, type(exc).__name__)


@contextlib.contextmanager
def pg_cursor(connect_fn: Callable[[], Any], *, commit: bool = True) -> Iterator[Any]:
    """Open a fresh DB-API connection and cursor; commit on write success, else roll back and close both."""
    conn = cursor = None
    try:
        conn = connect_fn()
        cursor = conn.cursor()
        yield cursor
        if commit:
            conn.commit()
    except Exception:
        if conn is not None and commit:
            _quiet(conn, "rollback")
        raise
    finally:
        if cursor is not None:
            _quiet(cursor, "close")
        if conn is not None:
            if not commit:
                _quiet(conn, "rollback")
            _quiet(conn, "close")


class PersistentPgConnection:
    """Single reusable DB-API connection that commits on success and discards itself on any failure."""

    def __init__(self, connect_fn: Callable[[], Any]) -> None:
        self._connect_fn = connect_fn
        self._conn: Any = None

    @contextlib.contextmanager
    def cursor(self, *, rollback_on_error: bool = False) -> Iterator[Any]:
        """Yield a cursor on the persistent connection, committing on exit or discarding on error."""
        conn = self._conn
        if conn is None or getattr(conn, "closed", False):
            conn = self._connect_fn()
            self._conn = conn
        cursor = None
        try:
            cursor = conn.cursor()
            yield cursor
            conn.commit()
        except Exception:
            if rollback_on_error:
                _quiet(conn, "rollback")
            self._conn = None
            _quiet(conn, "close")
            raise
        finally:
            if cursor is not None:
                _quiet(cursor, "close")

    def close(self) -> None:
        """Detach and close the persistent connection if open."""
        conn, self._conn = self._conn, None
        if conn is not None:
            _quiet(conn, "close")


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc).isoformat()
    return str(value)


def _summary(values: Sequence[Any], seconds: int) -> dict[str, Any]:
    samples, success, error, cancelled, partial, attempts, output_tokens, output_samples, *metrics = values
    output_tokens = None if output_tokens is None else int(output_tokens)
    return {
        "samples": samples, "success": success, "error": error, "cancelled": cancelled, "partial": partial,
        "attempts": int(attempts) if attempts is not None else attempts, "requests_per_s": samples / seconds,
        "output_tokens": output_tokens, "output_samples": output_samples,
        "output_tokens_per_s": None if output_tokens is None else output_tokens / seconds,
        "metrics": {m: dict(zip(("n", "p50", "p90", "p95"), (n, *(p or [None] * 3))))
                    for m, n, p in zip(METRICS, metrics[::2], metrics[1::2])},
    }


def _positive(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number.")
    return value


class PostgresPerfStore:
    """Content-free ``ucp_perf`` store over a PEP-249 connection factory; never fails construction."""

    def __init__(
        self, connect_fn: Callable[[], Any], *, retention_days: float = RETENTION_DAYS,
        max_rows: int | None = None, prune_batch: int = PRUNE_BATCH,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not callable(connect_fn):
            raise TypeError("connect_fn must be callable.")
        if max_rows is not None and (type(max_rows) is not int or max_rows <= 0):
            raise ValueError("max_rows must be a positive integer or None.")
        if type(prune_batch) is not int or prune_batch <= 0:
            raise ValueError("prune_batch must be a positive integer.")
        self._connect_fn = connect_fn
        self._retention_days = float(_positive(retention_days, "retention_days"))
        self._max_rows = max_rows
        self._prune_batch = prune_batch
        self._clock = clock
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._write_conn = PersistentPgConnection(connect_fn)
        self._schema = "pending"
        self._schema_error: str | None = None
        self._invalid = 0
        self._written = 0

    @property
    def retention_days(self) -> float:
        return self._retention_days

    @property
    def max_rows(self) -> int | None:
        return self._max_rows

    @property
    def prune_batch(self) -> int:
        return self._prune_batch

    def schema_status(self) -> str:
        """Return ``pending`` (not yet checked), ``ready`` or ``unavailable``."""
        with self._lock:
            return self._schema

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"schema": self._schema, "schema_error": self._schema_error, "written": self._written,
                    "invalid": self._invalid, "retention_days": self._retention_days, "max_rows": self._max_rows}

    def _migrate(self, cursor: Any) -> None:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", _ADVISORY_KEY)
        for statement in _CREATE_TABLES:
            cursor.execute(statement)
        cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
            ("ucp_perf", "records_v1"),
        )
        present = {row[0] for row in cursor.fetchall()}
        for name in COLUMNS:
            if name not in present:
                cursor.execute(f"ALTER TABLE {_RECORDS} ADD COLUMN IF NOT EXISTS {name} {_COLUMN_TYPES[name]}")
        cursor.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s AND tablename = %s",
                       ("ucp_perf", "records_v1"))
        indexes = {row[0] for row in cursor.fetchall()}
        for name, statement in _INDEXES.items():
            if name not in indexes:
                cursor.execute(statement)

    def ensure_schema(self) -> None:
        """Idempotently create or extend the legacy schema under an advisory lock; raise on failure."""
        try:
            with pg_cursor(self._connect_fn, commit=True) as cursor:
                self._migrate(cursor)
        except Exception as exc:
            with self._lock:
                self._schema, self._schema_error = "unavailable", type(exc).__name__
            raise
        with self._lock:
            self._schema, self._schema_error = "ready", None

    def try_ensure_schema(self) -> bool:
        """Run ``ensure_schema`` and degrade instead of raising; the outcome is visible in ``status``."""
        try:
            self.ensure_schema()
        except Exception as exc:
            _LOGGER.warning("Performance store unavailable: %s", type(exc).__name__)
            return False
        return True

    def write_batch(self, events: Sequence[PerfEvent]) -> int:
        """Insert valid events with ``ON CONFLICT (kind, id) DO NOTHING``; return newly inserted rows.

        Only previously unseen rows may move ``recording_since`` earlier. Invalid
        events are counted and skipped. The whole batch rolls back on error.
        """
        rows: list[dict[str, Any]] = []
        for event in events:
            if not isinstance(event, PerfEvent):
                raise TypeError("write_batch expects PerfEvent instances.")
            row = legacy_perf_row(event)
            if row is None:
                with self._lock:
                    self._invalid += 1
            else:
                rows.append(row)
        if not rows:
            return 0
        if self.schema_status() != "ready":
            self.ensure_schema()
        placeholders = "(" + ", ".join(["%s"] * len(COLUMNS)) + ")"
        sql = (f"INSERT INTO {_RECORDS} ({', '.join(COLUMNS)}) VALUES "
               + ", ".join([placeholders] * len(rows))
               + " ON CONFLICT (kind, id) DO NOTHING RETURNING at")
        params = tuple(row.get(name) for row in rows for name in COLUMNS)
        with self._write_lock:
            with self._write_conn.cursor(rollback_on_error=True) as cursor:
                cursor.execute(sql, params)
                inserted = [value for (value,) in cursor.fetchall()]
                if inserted:
                    first = min(inserted)
                    cursor.execute(_STATE_UPSERT, (first, first))
        with self._lock:
            self._written += len(inserted)
        return len(inserted)

    def close(self) -> None:
        """Close the persistent writer connection, if open."""
        with self._write_lock:
            self._write_conn.close()

    def query(
        self, window: str = "1h", kind: str = "request", filters: Mapping[str, str] | None = None,
        limit: int = 50, request_id: str | None = None, *, now: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Read-only windowed summary, per-group percentiles and newest rows; never initializes or prunes.

        Invalid parameters raise ValueError before connecting. Database errors
        return ``available: false`` with reason ``not_initialized`` or
        ``database_unavailable`` and no driver text.
        """
        if type(window) is not str or window not in WINDOWS:
            raise ValueError("invalid performance window")
        if type(kind) is not str or kind not in KINDS:
            raise ValueError("invalid performance kind")
        if type(limit) is not int or limit < 1:
            raise ValueError("invalid performance limit")
        limit = min(limit, MAX_ROWS)
        if filters is not None and not isinstance(filters, Mapping):
            raise ValueError("invalid performance filters")
        seconds = WINDOWS[window]
        until = now if now is not None else dt.datetime.now(dt.timezone.utc)
        since = until - dt.timedelta(seconds=seconds)
        clauses = ["kind = %s", "at >= %s", "at <= %s"]
        params: list[Any] = [kind, since, until]
        for name, value in (filters or {}).items():
            if name not in FILTER_FIELDS or not _label(value):
                raise ValueError("invalid performance filter")
            clauses.append(f"{name} = %s")
            params.append(value)
        if request_id is not None:
            if not _hex_id(request_id):
                raise ValueError("invalid performance request ID")
            clauses.append("request_id = %s")
            params.append(request_id.lower())
        envelope = {"window": window, "kind": kind, "since": _iso(since), "until": _iso(until),
                    "recording_since": None}
        try:
            return self._query(envelope, " AND ".join(clauses), tuple(params), seconds, limit)
        except Exception as exc:
            code = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
            reason = "not_initialized" if code in _MISSING_TABLE_CODES else "database_unavailable"
            return {**envelope, "available": False, "reason": reason}

    def _query(self, envelope: dict[str, Any], where: str, params: tuple[Any, ...], seconds: int,
               limit: int) -> dict[str, Any]:
        attempts = "COALESCE(SUM(attempts), 0)" if envelope["kind"] == "request" else "COUNT(*)"
        with pg_cursor(self._connect_fn, commit=False) as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor.execute(f"SELECT recording_since FROM {_STATE} WHERE singleton")
            start = cursor.fetchone()
            cursor.execute(
                f"SELECT GROUPING({_GROUP_SQL}) AS grouping_key, {_GROUP_SQL}, COUNT(*) AS samples, "
                "COUNT(*) FILTER (WHERE status = 'success'), COUNT(*) FILTER (WHERE status = 'error'), "
                "COUNT(*) FILTER (WHERE status = 'cancelled'), COUNT(*) FILTER (WHERE status = 'partial'), "
                f"{attempts}, SUM(output_tokens), COUNT(output_tokens), {_METRIC_SQL} "
                f"FROM {_RECORDS} WHERE {where} "
                f"GROUP BY GROUPING SETS ((), ({_GROUP_SQL})) "
                f"ORDER BY grouping_key DESC, samples DESC, {_GROUP_SQL} LIMIT %s",
                (*params, MAX_GROUPS + 2),
            )
            totals, *groups = cursor.fetchall()
            cursor.execute(
                f"SELECT {', '.join(COLUMNS)} FROM {_RECORDS} WHERE {where} ORDER BY at DESC, id DESC LIMIT %s",
                (*params, limit),
            )
            rows = cursor.fetchall()
        offset = 1 + len(GROUP_FIELDS)
        return {
            **envelope, "available": True, "recording_since": _iso(start[0]) if start else None,
            "summary": _summary(totals[offset:], seconds),
            "groups": [dict(zip(GROUP_FIELDS, group[1:offset]), **_summary(group[offset:], seconds))
                       for group in groups[:MAX_GROUPS]],
            "groups_truncated": len(groups) > MAX_GROUPS,
            "rows": [{key: (_iso(value) if key == "at" else value) for key, value in zip(COLUMNS, row)
                      if value is not None} for row in rows],
        }

    def prune_expired(self, now_epoch: float | None = None, *, batch_limit: int | None = None) -> int:
        """Delete one bounded batch of rows older than the retention (and over ``max_rows`` if set)."""
        now = self._clock() if now_epoch is None else _positive(now_epoch, "now_epoch")
        limit = self._prune_batch if batch_limit is None else batch_limit
        if type(limit) is not int or limit <= 0:
            raise ValueError("batch_limit must be a positive integer.")
        cutoff = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc) - dt.timedelta(days=self._retention_days)
        with pg_cursor(self._connect_fn, commit=True) as cursor:
            cursor.execute(_PRUNE_AGE, (cutoff, limit))
            deleted = max(cursor.rowcount, 0) if type(cursor.rowcount) is int else 0
            if self._max_rows is not None and deleted < limit:
                cursor.execute(_PRUNE_OVERFLOW, (self._max_rows, limit - deleted))
                deleted += max(cursor.rowcount, 0) if type(cursor.rowcount) is int else 0
            return deleted


class PerfMaintenance:
    """Lifespan-owned background job: migrate when needed, then prune in bounded batches.

    Runs every ``interval_s`` and switches to ``catchup_interval_s`` while a
    full batch was deleted. Database outages are logged and retried.
    """

    def __init__(
        self, store: PostgresPerfStore, *, interval_s: float = PRUNE_INTERVAL_S,
        catchup_interval_s: float = PRUNE_CATCHUP_INTERVAL_S, paused: Callable[[], bool] | None = None,
    ) -> None:
        self._store = store
        self._catchup = catchup_interval_s
        self._last_pruned: int | None = None
        self._job = PeriodicJob("perf-maintenance", self.run_once, interval_s=interval_s, paused=paused)

    def run_once(self) -> float | None:
        """Migrate if the schema is not ready, prune one batch, and return a catch-up delay if needed."""
        if self._store.schema_status() != "ready":
            self._store.ensure_schema()
        deleted = self._store.prune_expired()
        self._last_pruned = deleted
        return self._catchup if deleted >= self._store.prune_batch else None

    def start(self) -> bool:
        return self._job.start()

    def stop(self, timeout: float = 3.0) -> bool:
        return self._job.stop(timeout)

    def status(self) -> dict[str, Any]:
        return {**self._job.status(), "last_pruned": self._last_pruned, "store": self._store.status()}
