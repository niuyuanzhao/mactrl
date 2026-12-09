"""Persisted explanation jobs, immutable attempts, and display-only CAS."""

from __future__ import annotations

import asyncio
import sqlite3
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import uuid4

from mpcore.sqlite import Migration, SqliteStore
from mpcore.watch import WatchHub, WatchSubscription

_Status = Literal["running", "completed", "failed", "canceled", "superseded"]
_SCHEMA = """
CREATE TABLE attempts (
    id TEXT PRIMARY KEY, turn_id TEXT NOT NULL, generation INTEGER NOT NULL,
    UNIQUE(turn_id, generation), UNIQUE(turn_id, id)
);
CREATE TABLE turns (
    id TEXT PRIMARY KEY, selected TEXT NOT NULL, rev INTEGER NOT NULL,
    FOREIGN KEY (id, selected) REFERENCES attempts(turn_id, id)
);
CREATE TABLE jobs (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'canceled', 'superseded'))
);
CREATE TABLE attempt_results (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id), content TEXT NOT NULL
);
"""
_FAILED_STATUS_MIGRATION = """
CREATE TABLE jobs_v2 (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'failed', 'canceled', 'superseded'))
);
INSERT INTO jobs_v2 (attempt_id, status) SELECT attempt_id, status FROM jobs;
DROP TABLE jobs;
ALTER TABLE jobs_v2 RENAME TO jobs;
"""
_JOB_QUERY = (
    "SELECT a.turn_id, a.id, a.generation, j.status, r.content "
    "FROM attempts a JOIN jobs j ON j.attempt_id = a.id "
    "LEFT JOIN attempt_results r ON r.attempt_id = a.id "
)


@dataclass(frozen=True, slots=True)
class JobState:
    turn_id: str
    attempt_id: str
    generation: int
    status: _Status
    result: str | None = None


@dataclass(frozen=True, slots=True)
class TurnState:
    turn_id: str
    attempt_id: str
    rev: int


class ExplainerEngine:
    """Own one derived database and publish its mutations on one watch loop.

    Storage calls are synchronous; async callers should run them off-loop.
    Subscriptions are loop-local. Events describe committed changes and carry
    a per-engine epoch. Clients must refresh persisted state on watch_sync or
    resync, and resume using the last applied sequence and epoch together.
    """

    def __init__(self, db_path: Path | str, *, bus_capacity: int = 256) -> None:
        if type(bus_capacity) is not int or bus_capacity < 1:
            raise ValueError("Bus capacity must be a positive integer")
        self._epoch = uuid4().hex
        self._bus = WatchHub(
            replay_capacity=bus_capacity, queue_capacity=bus_capacity,
            on_overflow="resync", snapshot_fn=self._refresh_data,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._publish_lock = Lock()
        self._watch_lock = Lock()
        self._pending: deque[tuple[str, dict]] = deque(maxlen=bus_capacity)
        self._drain_scheduled = False
        self._store = SqliteStore(
            db_path,
            (
                Migration(1, "explainer", _SCHEMA),
                Migration(2, "explainer_failed_status", _FAILED_STATUS_MIGRATION),
            ),
        )

    def start_job(self, turn_id: str) -> JobState:
        return self._start(turn_id, retry=False)

    def start_retry_job(self, turn_id: str) -> JobState:
        return self._start(turn_id, retry=True)

    def _start(self, turn_id: str, *, retry: bool) -> JobState:
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise ValueError("Turn ID is required")

        def start(conn: sqlite3.Connection) -> tuple[JobState, JobState | None]:
            prior = conn.execute(
                "SELECT id, generation FROM attempts WHERE turn_id = ? ORDER BY generation DESC LIMIT 1",
                (turn_id,),
            ).fetchone()
            if prior is None and retry:
                raise LookupError("Cannot retry an unknown explanation turn")
            if prior is not None and not retry:
                raise ValueError("Explanation turn already exists")
            superseded = None
            if prior is not None:
                changed = conn.execute(
                    "UPDATE jobs SET status = 'superseded' WHERE attempt_id = ? AND status = 'running'",
                    (prior["id"],),
                ).rowcount
                if changed:
                    superseded = JobState(turn_id, prior["id"], prior["generation"], "superseded")
            job = JobState(turn_id, uuid4().hex, 1 if prior is None else prior["generation"] + 1, "running")
            conn.execute("INSERT INTO attempts VALUES (?, ?, ?)", (job.attempt_id, turn_id, job.generation))
            conn.execute("INSERT INTO jobs VALUES (?, 'running')", (job.attempt_id,))
            if prior is None:
                conn.execute("INSERT INTO turns VALUES (?, ?, 1)", (turn_id, job.attempt_id))
            return job, superseded

        with self._publish_lock:
            job, superseded = self._store.transaction(start)
            if superseded is not None:
                self._emit("job_superseded", asdict(superseded))
            self._emit("job_started", asdict(job))
            return job

    def cancel_job(self, attempt_id: str, generation: int) -> JobState | None:
        return self._finish(attempt_id, generation, "canceled")

    def fail_job(self, attempt_id: str, generation: int) -> JobState | None:
        return self._finish(attempt_id, generation, "failed")

    def complete_job(self, attempt_id: str, generation: int, result: str) -> JobState | None:
        if not isinstance(result, str):
            raise TypeError("Job result must be text")
        return self._finish(attempt_id, generation, "completed", result)

    def _finish(
        self, attempt_id: str, generation: int, status: Literal["canceled", "failed", "completed"],
        result: str | None = None,
    ) -> JobState | None:
        if type(generation) is not int or not 1 <= generation < 2**63:
            raise ValueError("Invalid job generation")

        def finish(conn: sqlite3.Connection) -> JobState | None:
            attempt = conn.execute(
                "SELECT turn_id FROM attempts WHERE id = ? AND generation = ?", (attempt_id, generation),
            ).fetchone()
            if attempt is None or not conn.execute(
                "UPDATE jobs SET status = ? WHERE attempt_id = ? AND status = 'running'", (status, attempt_id),
            ).rowcount:
                return None
            if status == "completed":
                conn.execute("INSERT INTO attempt_results VALUES (?, ?)", (attempt_id, result))
            return JobState(attempt["turn_id"], attempt_id, generation, status, result)

        with self._publish_lock:
            job = self._store.transaction(finish)
            if job is not None:
                self._emit(f"job_{status}", asdict(job))
            return job

    def switch_attempt(self, turn_id: str, attempt_id: str, *, expected_rev: int) -> TurnState | None:
        if type(expected_rev) is not int or not 1 <= expected_rev < 2**63:
            raise ValueError("Invalid expected revision")

        def switch(conn: sqlite3.Connection) -> TurnState | None:
            row = conn.execute(
                "UPDATE turns SET selected = ?, rev = rev + 1 WHERE id = ? AND rev = ? "
                "AND EXISTS (SELECT 1 FROM attempts WHERE id = ? AND turn_id = turns.id) RETURNING rev",
                (attempt_id, turn_id, expected_rev, attempt_id),
            ).fetchone()
            return None if row is None else TurnState(turn_id, attempt_id, row["rev"])

        with self._publish_lock:
            state = self._store.transaction(switch)
            if state is not None:
                self._emit("attempt_switched", asdict(state))
            return state

    def get_turn_state(self, turn_id: str) -> TurnState | None:
        row = self._store.read(lambda conn: conn.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone())
        return None if row is None else TurnState(row["id"], row["selected"], row["rev"])

    def get_job(self, attempt_id: str) -> JobState | None:
        row = self._store.read(lambda conn: conn.execute(_JOB_QUERY + "WHERE a.id = ?", (attempt_id,)).fetchone())
        return None if row is None else JobState(*row)

    def list_jobs(self, *, offset: int = 0, limit: int = 50) -> tuple[JobState, ...]:
        """Page persisted jobs in creation order after a watch refresh."""
        if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or limit < 1:
            raise ValueError("Invalid job pagination")
        rows = self._store.read(lambda conn: conn.execute(
            _JOB_QUERY + "ORDER BY a.rowid LIMIT ? OFFSET ?", (min(limit, 200), offset),
        ).fetchall())
        return tuple(JobState(*row) for row in rows)

    def list_recent_jobs(self, *, limit: int = 200) -> tuple[JobState, ...]:
        """Return active jobs first, then the newest historical jobs up to ``limit``."""
        if type(limit) is not int or limit < 1:
            raise ValueError("Invalid job limit")
        rows = self._store.read(lambda conn: conn.execute(
            _JOB_QUERY + "ORDER BY (j.status = 'running') DESC, a.rowid DESC LIMIT ?",
            (min(limit, 200),),
        ).fetchall())
        return tuple(JobState(*row) for row in rows)

    def list_turn_attempts(self, turn_id: str) -> tuple[JobState, ...]:
        """Return all attempts belonging to one turn ordered by generation."""
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise ValueError("Turn ID is required")
        rows = self._store.read(lambda conn: conn.execute(
            _JOB_QUERY + "WHERE a.turn_id = ? ORDER BY a.generation ASC",
            (turn_id,),
        ).fetchall())
        return tuple(JobState(*row) for row in rows)

    def subscribe(self, *, after_seq: int | None = None, after_epoch: str | None = None) -> WatchSubscription:
        """Resume a cursor from this engine, or deliver an immediate refresh frame."""
        loop = asyncio.get_running_loop()
        with self._watch_lock:
            if self._loop is not None and self._loop is not loop:
                raise RuntimeError("Explainer watch is bound to a different event loop")
            self._loop = loop
            if after_seq is not None and after_epoch != self._epoch:
                after_seq = -1  # Outside the hub's cursor range, even at sequence zero.
            return self._bus.subscribe(after_seq=after_seq)

    def _refresh_data(self) -> dict:
        return {"refresh_required": True, "bus_epoch": self._epoch}

    def _emit(self, event: str, data: dict) -> None:
        data = {**data, "bus_epoch": self._epoch}
        with self._watch_lock:
            if self._loop is None:
                self._bus.publish(event, data)
                return
            if self._loop.is_closed():
                # The mutation is durable; the closed loop cannot deliver it.
                self._pending.clear()
                self._drain_scheduled = False
                return
            # Even a loop-local producer must join the queue behind older commits.
            if len(self._pending) == self._pending.maxlen:
                self._pending.clear()
                # Publish the gap through the hub so a reconnect also sees it.
                self._pending.append(("resync", self._refresh_data()))
            else:
                self._pending.append((event, data))
            if not self._drain_scheduled:
                try:
                    self._loop.call_soon_threadsafe(self._drain_pending)
                except RuntimeError:
                    if not self._loop.is_closed():
                        raise
                    self._pending.clear()
                else:
                    self._drain_scheduled = True

    def _drain_pending(self) -> None:
        with self._watch_lock:
            budget = len(self._pending)
        # Bound work per loop turn without blocking producers during fan-out.
        try:
            for _ in range(budget):
                with self._watch_lock:
                    if not self._pending:
                        break
                    event, data = self._pending.popleft()
                self._bus.publish(event, data)
        finally:
            with self._watch_lock:
                if self._pending:
                    asyncio.get_running_loop().call_soon(self._drain_pending)
                else:
                    self._drain_scheduled = False

    def close(self) -> None:
        with self._publish_lock:
            self._store.close()
