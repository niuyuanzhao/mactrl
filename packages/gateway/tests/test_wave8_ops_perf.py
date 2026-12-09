"""Wave 8 C1: ``ucp_perf`` legacy layout, migration, pruning, queries and the ``/__perf`` router."""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from mpgateway.perf_api import PerfQueryBusy, PerfQueryPool, build_perf_router, perf_query_params
from mpgateway.perf_pg import COLUMNS, WINDOWS, PerfMaintenance, PostgresPerfStore, legacy_perf_row
from mpgateway.telemetry import BoundedTelemetrySink, PerfEvent

RID = "a" * 32
RID2 = "b" * 32
NOW = dt.datetime(2026, 12, 5, 12, 0, tzinfo=dt.timezone.utc)
_LEGACY_INDEXES = {"perf_v1_window": ("kind", "at", "id"), "perf_v1_request": ("request_id", "kind", "at", "id"),
                   "perf_v1_expiry": ("at", "id", "kind")}


class PgError(Exception):
    def __init__(self, pgcode: str | None = None) -> None:
        super().__init__("server text with password=hunter2")
        self.pgcode = pgcode


def _percentiles(values: list[float]) -> list[float] | None:
    if not values:
        return None
    ordered = sorted(values)
    out = []
    for q in (0.5, 0.9, 0.95):
        pos = q * (len(ordered) - 1)
        lo, hi = int(pos), min(int(pos) + 1, len(ordered) - 1)
        out.append(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))
    return out


class FakePg:
    """In-memory model of the ``ucp_perf`` objects reached through a DB-API connection factory."""

    def __init__(self, *, legacy: bool = False, missing_columns: tuple[str, ...] = (), down: bool = False) -> None:
        self.down = down
        self.columns: set[str] | None = None
        self.indexes: set[str] = set()
        self.state_table = False
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.recording_since: dt.datetime | None = None
        self.executed: list[str] = []
        self.connects = 0
        self.fail_queries: Exception | None = None
        if legacy:
            self.columns = set(COLUMNS) - set(missing_columns)
            self.indexes = set(_LEGACY_INDEXES)
            self.state_table = True

    def connect(self) -> FakeConn:
        self.connects += 1
        if self.down:
            raise PgError()
        return FakeConn(self)


class FakeConn:
    def __init__(self, db: FakePg) -> None:
        self.db = db
        self.closed = False
        self.read_only = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        self.read_only = False

    def close(self) -> None:
        self.closed = True


class FakeCursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.db = conn.db
        self.rowcount = -1
        self._rows: list[tuple[Any, ...]] = []

    def close(self) -> None:
        pass

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def _where(self, sql: str, params: tuple[Any, ...]) -> tuple[list[dict[str, Any]], tuple[Any, ...]]:
        clause = re.search(r"FROM ucp_perf\.records_v1 WHERE (.*?)(?: GROUP BY| ORDER BY)", sql).group(1)
        parts = clause.split(" AND ")
        values, rest = params[:len(parts)], params[len(parts):]
        rows = list(self.db.records.values())
        for part, value in zip(parts, values):
            name, op = part.split()[:2]
            if op == "=":
                rows = [r for r in rows if r.get(name) == value]
            elif op == ">=":
                rows = [r for r in rows if r[name] >= value]
            else:
                rows = [r for r in rows if r[name] <= value]
        return rows, rest

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> None:
        norm = " ".join(sql.split())
        self.db.executed.append(norm)
        params = tuple(params or ())
        db = self.db
        if self.conn.read_only and not norm.startswith(("SELECT", "SET TRANSACTION")):
            raise AssertionError(f"write inside read-only transaction: {norm}")
        if db.fail_queries is not None and norm.startswith(("SELECT recording_since", "SELECT GROUPING")):
            raise db.fail_queries
        if norm.startswith("SELECT pg_advisory_xact_lock"):
            return
        if norm.startswith("CREATE SCHEMA"):
            return
        if norm.startswith("CREATE TABLE IF NOT EXISTS ucp_perf.records_v1"):
            if db.columns is None:
                db.columns = set(COLUMNS)
            return
        if norm.startswith("CREATE TABLE IF NOT EXISTS ucp_perf.state_v1"):
            db.state_table = True
            return
        if norm.startswith("SELECT column_name FROM information_schema.columns"):
            self._rows = [(c,) for c in sorted(db.columns or ())]
            return
        if norm.startswith("ALTER TABLE ucp_perf.records_v1 ADD COLUMN IF NOT EXISTS"):
            db.columns.add(norm.split()[8])
            return
        if norm.startswith("SELECT indexname FROM pg_indexes"):
            self._rows = [(i,) for i in sorted(db.indexes)]
            return
        if norm.startswith("CREATE INDEX"):
            name = norm.split()[5]
            referenced = re.search(r"\((.*)\)", norm).group(1).replace(" DESC", "").split(", ")
            missing = [c for c in referenced if c not in (db.columns or ())]
            if missing:
                raise PgError("42703")
            db.indexes.add(name)
            return
        if norm.startswith("INSERT INTO ucp_perf.records_v1"):
            if db.columns is None:
                raise PgError("42P01")
            cols = re.search(r"\((.*?)\) VALUES", norm).group(1).split(", ")
            assert tuple(cols) == COLUMNS and "ON CONFLICT (kind, id) DO NOTHING RETURNING at" in norm
            returned = []
            for start in range(0, len(params), len(cols)):
                row = dict(zip(cols, params[start:start + len(cols)]))
                key = (row["kind"], row["id"])
                if key not in db.records:
                    db.records[key] = row
                    returned.append((row["at"],))
            self._rows = returned
            return
        if norm.startswith("INSERT INTO ucp_perf.state_v1"):
            first, again = params
            assert first == again
            if db.recording_since is None or first < db.recording_since:
                db.recording_since = first
            return
        if norm.startswith("WITH expired AS"):
            cutoff, limit = params
            victims = sorted((r for r in db.records.values() if r["at"] < cutoff),
                             key=lambda r: (r["at"], r["id"], r["kind"]))[:limit]
            for row in victims:
                del db.records[(row["kind"], row["id"])]
            self.rowcount = len(victims)
            return
        if norm.startswith("WITH overflow AS"):
            offset, limit = params
            ordered = sorted(db.records.values(), key=lambda r: (r["at"], r["id"]), reverse=True)
            victims = ordered[offset:offset + limit]
            for row in victims:
                del db.records[(row["kind"], row["id"])]
            self.rowcount = len(victims)
            return
        if norm == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY":
            self.conn.read_only = True
            return
        if norm.startswith("SELECT recording_since FROM ucp_perf.state_v1"):
            if not db.state_table:
                raise PgError("42P01")
            self._rows = [(db.recording_since,)] if db.recording_since else []
            return
        if norm.startswith("SELECT GROUPING("):
            rows, rest = self._where(norm, params)
            (limit,) = rest
            request = "COALESCE(SUM(attempts), 0)" in norm

            def summary(sample: list[dict[str, Any]]) -> list[Any]:
                tokens = [r["output_tokens"] for r in sample if r.get("output_tokens") is not None]
                out: list[Any] = [len(sample)] + [sum(1 for r in sample if r["status"] == s)
                                                  for s in ("success", "error", "cancelled", "partial")]
                out.append(sum(r.get("attempts") or 0 for r in sample) if request else len(sample))
                out += [sum(tokens) if tokens else None, len(tokens)]
                for metric in ("total_ms", "first_content_ms", "first_text_ms", "output_tps"):
                    values = [r[metric] for r in sample if r.get(metric) is not None]
                    out += [len(values), _percentiles(values)]
                return out

            groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
            for row in rows:
                groups.setdefault(tuple(row.get(k) for k in ("channel", "route", "candidate", "model")), []).append(row)
            out = [(15, None, None, None, None, *summary(rows))]
            out += [(0, *key, *summary(sample)) for key, sample in sorted(groups.items(), key=lambda kv: -len(kv[1]))]
            self._rows = out[:limit]
            return
        if norm.startswith("SELECT v, id, request_id"):
            rows, rest = self._where(norm, params)
            (limit,) = rest
            rows.sort(key=lambda r: (r["at"], r["id"]), reverse=True)
            self._rows = [tuple(r.get(c) for c in COLUMNS) for r in rows[:limit]]
            return
        raise AssertionError(f"unexpected SQL: {norm}")


def _event(kind: str = "request", *, rid: str = RID, at: float | None = None, **extra: Any) -> PerfEvent:
    fields: dict[str, Any] = dict(
        event_id=("c" * 32), request_id=rid, kind=kind, route="reasoning", candidate="cand-a",
        model="model-a", channel="chan-a", status="success", total_ms=1000.0, recorded_at=at or NOW.timestamp(),
    )
    fields.update(extra)
    return PerfEvent(**fields)


def test_perf_event_gains_optional_legacy_fields_without_breaking_callers() -> None:
    event = PerfEvent(event_id="e", request_id="r", kind="attempt", route="x", candidate=None, model=None,
                      channel=None, status="error", total_ms=1.0, recorded_at=1.0)
    for name in ("path", "effort", "mode", "transport", "attempt_no", "attempts", "failures", "first_text_ms",
                 "last_content_ms", "terminal_ms", "client_stream", "upstream_stream"):
        assert getattr(event, name) is None
    with pytest.raises(ValueError):
        PerfEvent.model_validate({**event.model_dump(), "prompt": "must not be recorded"})


def test_legacy_row_mapping_keys_labels_and_rates() -> None:
    request = legacy_perf_row(_event(path="/v1/messages", effort="high", attempts=2, failures=1,
                                     proxy_observed_tps=42.5, client_stream=True, http_status=200,
                                     first_text_ms=12.0, mode="live", transport="native"))
    assert request is not None and request["id"] == RID and request["request_id"] == RID and request["v"] == 1
    assert request["at"] == NOW and request["output_tps"] == 42.5 and request["client_stream"] is True
    attempt = legacy_perf_row(_event("attempt", attempt_no=3, rid=RID.upper()))
    assert attempt is not None and attempt["id"] == f"{RID}:3" and attempt["request_id"] == RID
    legacy_style = legacy_perf_row(_event("attempt", event_id="d" * 32))
    assert legacy_style is not None and legacy_style["id"] == "d" * 32
    # Malformed optional values become unknown; malformed identities drop the row.
    sloppy = legacy_perf_row(_event(route="has space", http_status=99, total_ms=1e16))
    assert sloppy is not None and "route" not in sloppy and "http_status" not in sloppy and "total_ms" not in sloppy
    assert legacy_perf_row(_event(rid="req-not-hex")) is None
    assert legacy_perf_row(_event("attempt", event_id=RID)) is None


def test_startup_on_existing_legacy_table_never_recreates_or_fails() -> None:
    db = FakePg(legacy=True)
    store = PostgresPerfStore(db.connect)
    assert db.connects == 0, "construction must not touch the database"
    assert store.schema_status() == "pending"
    store.ensure_schema()
    assert store.schema_status() == "ready"
    assert not [s for s in db.executed if s.startswith(("ALTER", "CREATE INDEX", "DROP"))]
    # Negative control: the previous rewrite index over non-legacy columns fails on this table.
    with pytest.raises(PgError):
        FakeCursor(FakeConn(db)).execute(
            "CREATE INDEX IF NOT EXISTS idx_old ON ucp_perf.records_v1 (recorded_at DESC, event_id DESC)")


def test_migration_adds_missing_columns_and_indexes_without_dropping() -> None:
    db = FakePg(legacy=True, missing_columns=("transport", "upstream_stream"))
    db.indexes.discard("perf_v1_expiry")
    store = PostgresPerfStore(db.connect)
    store.ensure_schema()
    altered = [s for s in db.executed if s.startswith("ALTER")]
    assert len(altered) == 2 and all("ADD COLUMN IF NOT EXISTS" in s for s in altered)
    assert any("upstream_stream boolean" in s for s in altered) and any("transport text" in s for s in altered)
    assert db.indexes == set(_LEGACY_INDEXES)
    assert not any(re.search(r"\b(DROP|RENAME)\b", s) for s in db.executed)
    assert db.executed[0].startswith("SELECT pg_advisory_xact_lock")
    fresh = FakePg()
    PostgresPerfStore(fresh.connect).ensure_schema()
    assert fresh.columns == set(COLUMNS) and fresh.indexes == set(_LEGACY_INDEXES) and fresh.state_table


def test_database_outage_degrades_instead_of_failing_startup() -> None:
    db = FakePg(down=True)
    store = PostgresPerfStore(db.connect)
    assert store.try_ensure_schema() is False
    status = store.status()
    assert status["schema"] == "unavailable" and status["schema_error"] == "PgError"
    assert "hunter2" not in repr(status)
    maintenance = PerfMaintenance(store)
    assert maintenance._job.run_once() is None
    assert maintenance.status()["failures"] == 1 and maintenance.status()["store"]["schema"] == "unavailable"
    db.down = False
    assert maintenance._job.run_once() is None
    assert store.schema_status() == "ready"


def test_writes_are_idempotent_and_only_new_rows_move_recording_since() -> None:
    db = FakePg()
    store = PostgresPerfStore(db.connect)
    first = _event(at=NOW.timestamp() - 60)
    second = _event("attempt", attempt_no=1, at=NOW.timestamp() - 30)
    assert store.write_batch([first, second, _event(rid="not-hex")]) == 2
    assert store.status()["invalid"] == 1 and store.schema_status() == "ready"
    assert db.recording_since == NOW - dt.timedelta(seconds=60)
    retry = _event(at=NOW.timestamp() - 600)  # Same (kind, id) as `first`, earlier timestamp.
    assert store.write_batch([retry]) == 0
    assert db.recording_since == NOW - dt.timedelta(seconds=60)
    sink = BoundedTelemetrySink(batch_callback=store.write_batch)
    assert sink.enqueue(_event(rid=RID2))
    sink.flush()
    assert (("request", RID2)) in db.records
    assert sink.close(1.0)


def test_query_returns_legacy_shape_with_percentiles() -> None:
    db = FakePg()
    store = PostgresPerfStore(db.connect)
    events = [_event(rid=f"{i:032x}", at=NOW.timestamp() - 10 * (i + 1), total_ms=float(100 * (i + 1)),
                     output_tokens=10, attempts=2, status="success" if i else "partial") for i in range(5)]
    store.write_batch(events)
    data = store.query("1h", "request", {"route": "reasoning"}, 3, now=NOW)
    assert data["available"] is True and data["window"] == "1h" and data["kind"] == "request"
    assert data["until"] == NOW.isoformat() and data["since"] == (NOW - dt.timedelta(hours=1)).isoformat()
    summary = data["summary"]
    assert (summary["samples"], summary["success"], summary["partial"], summary["attempts"]) == (5, 4, 1, 10)
    assert summary["requests_per_s"] == 5 / 3600 and summary["output_tokens"] == 50
    assert summary["output_tokens_per_s"] == 50 / 3600 and summary["output_samples"] == 5
    assert summary["metrics"]["total_ms"] == {"n": 5, "p50": 300.0, "p90": 460.0, "p95": 480.0}
    assert summary["metrics"]["first_text_ms"] == {"n": 0, "p50": None, "p90": None, "p95": None}
    assert data["groups"][0]["route"] == "reasoning" and data["groups_truncated"] is False
    assert len(data["rows"]) == 3 and data["rows"][0]["id"] == f"{0:032x}"
    assert data["rows"][0]["at"] == (NOW - dt.timedelta(seconds=10)).isoformat()
    assert "first_text_ms" not in data["rows"][0]
    assert data["recording_since"] == (NOW - dt.timedelta(seconds=50)).isoformat()
    commits = [s for s in db.executed if s.startswith(("INSERT", "WITH", "ALTER"))]
    store.query("24h", now=NOW)
    assert [s for s in db.executed if s.startswith(("INSERT", "WITH", "ALTER"))] == commits


def test_query_validation_and_failure_reasons_never_leak_driver_text() -> None:
    db = FakePg()
    store = PostgresPerfStore(db.connect)
    for kwargs in ({"window": "2h"}, {"kind": "other"}, {"limit": 0}, {"filters": {"status": "x"}},
                   {"filters": {"route": "bad value"}}, {"request_id": "nope"}):
        with pytest.raises(ValueError):
            store.query(**kwargs)
    assert db.connects == 0
    db.fail_queries = PgError("42P01")
    assert store.query(now=NOW)["reason"] == "not_initialized"
    db.fail_queries = PgError("08006")
    failure = store.query(now=NOW)
    assert failure["available"] is False and failure["reason"] == "database_unavailable"
    assert "summary" not in failure and "hunter2" not in repr(failure)


def test_pruning_follows_retention_batches_and_optional_row_cap() -> None:
    db = FakePg()
    clock = [NOW.timestamp()]
    store = PostgresPerfStore(db.connect, prune_batch=2, clock=lambda: clock[0])
    old = [_event(rid=f"{i:032x}", at=NOW.timestamp() - 9 * 86400 - i) for i in range(3)]
    fresh = [_event(rid=f"{i + 10:032x}", at=NOW.timestamp() - 3600) for i in range(2)]
    store.write_batch(old + fresh)
    maintenance = PerfMaintenance(store, interval_s=60, catchup_interval_s=0.5)
    assert maintenance.run_once() == 0.5  # A full batch schedules the catch-up interval.
    assert maintenance.run_once() is None
    assert len(db.records) == 2 and maintenance.status()["last_pruned"] == 1
    capped = PostgresPerfStore(db.connect, max_rows=1, clock=lambda: clock[0])
    assert capped.prune_expired() == 1 and len(db.records) == 1


def test_maintenance_is_a_lifespan_start_stop_job() -> None:
    db = FakePg()
    ran = threading.Event()
    store = PostgresPerfStore(db.connect)
    original = store.prune_expired

    def prune(*args: Any, **kwargs: Any) -> int:
        ran.set()
        return original(*args, **kwargs)

    store.prune_expired = prune  # type: ignore[method-assign]
    maintenance = PerfMaintenance(store, interval_s=30)
    assert maintenance.start()
    assert ran.wait(2)
    assert maintenance.stop(2) is True
    assert maintenance.status()["state"] == "stopped" and store.schema_status() == "ready"


def _perf_app(store: PostgresPerfStore | None, **kwargs: Any) -> Any:
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(build_perf_router(store, **kwargs))
    return app


async def _get(app: Any, url: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
        return await client.get(url)


def test_perf_router_params_shape_and_queue_view() -> None:
    db = FakePg()
    store = PostgresPerfStore(db.connect)
    store.write_batch([_event(at=time.time() - 5)])
    telemetry = BoundedTelemetrySink(max_items=7)
    app = _perf_app(store, telemetry=telemetry)
    ok = asyncio.run(_get(app, "/__perf?window=1h&kind=request&route=reasoning&limit=5"))
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
    body = ok.json()
    assert body["available"] is True and body["summary"]["samples"] == 1
    assert body["queue"] == {"depth": 0, "pending": 0, "capacity": 7, "dropped": 0}
    for bad in ("/__perf?window=2h", "/__perf?limit=101", "/__perf?route=a&route=b", "/__perf?status=x",
                "/__perf?route=has%20space"):
        reply = asyncio.run(_get(app, bad))
        assert reply.status_code == 400 and reply.json() == {"available": False, "error": "invalid_query"}
    disabled = asyncio.run(_get(_perf_app(None), "/__perf"))
    assert disabled.status_code == 503 and disabled.json() == {"available": False, "error": "disabled"}
    db.fail_queries = PgError("08006")
    unavailable = asyncio.run(_get(app, "/__perf"))
    assert unavailable.status_code == 503 and unavailable.json()["reason"] == "database_unavailable"


def test_perf_query_pool_refuses_when_full_and_times_out() -> None:
    release = threading.Event()

    class SlowStore:
        def query(self, **_: Any) -> dict[str, Any]:
            release.wait(5)
            return {"available": True}

    pool = PerfQueryPool(workers=1)
    app = _perf_app(SlowStore(), pool=pool, timeout_s=0.2)  # type: ignore[arg-type]

    async def run() -> tuple[httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker") as client:
            first = asyncio.create_task(client.get("/__perf"))
            await asyncio.sleep(0.05)
            second = await client.get("/__perf")
            return await first, second

    slow, busy = asyncio.run(run())
    assert slow.status_code == 504 and slow.json()["error"] == "timeout" and slow.headers["retry-after"] == "1"
    assert busy.status_code == 503 and busy.json()["error"] == "busy"
    status = pool.status()
    assert status["expired"] == 1 and status["rejected"] == 1 and status["pending"] == 1
    release.set()
    deadline = time.monotonic() + 2
    while pool.status()["pending"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pool.status()["pending"] == 0 and pool.status()["completed"] == 1
    pool.close()
    with pytest.raises(PerfQueryBusy):
        asyncio.run(pool.run(lambda: None, timeout_s=1))


def test_perf_params_reject_unknown_keys() -> None:
    from starlette.requests import Request

    request = Request({"type": "http", "query_string": b"window=24h&model=m-1", "headers": []})
    assert perf_query_params(request) == {"window": "24h", "model": "m-1"}


@pytest.mark.skipif(not os.environ.get("MP_PARITY_LEGACY_ROOT"), reason="MP_PARITY_LEGACY_ROOT not set")
def test_parity_columns_and_windows_match_legacy_perf_store() -> None:
    source = Path(os.environ["MP_PARITY_LEGACY_ROOT"]) / "docker" / "uniclaudeproxy" / "perf_store.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    values: dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name == "_INT_FIELDS" and isinstance(node.value, ast.Dict):
                values[name] = tuple(key.value for key in node.value.keys)  # type: ignore[union-attr]
            elif name in {"_REQUIRED", "_LABEL_FIELDS", "_FLOAT_FIELDS", "_BOOL_FIELDS", "WINDOWS"}:
                values[name] = ast.literal_eval(node.value)
    legacy_columns = (*values["_REQUIRED"], *values["_LABEL_FIELDS"], *values["_INT_FIELDS"],
                      *values["_FLOAT_FIELDS"], *values["_BOOL_FIELDS"])
    assert legacy_columns == COLUMNS
    assert values["WINDOWS"] == dict(WINDOWS)
