"""Local executable artifact catalog and append-only computation receipts."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from mpcore.fs import file_lock, resolve_within_root, sha256_hex, write_file_locked
from mpcore.paths import plugin_state_dir
from mpcore.scoped_fs import fts_literal
from mpcore.sqlite import Migration, SqliteStore

from mpcompute.models import ComputeArtifactSpec, ComputeResult, ReceiptRecord

_MIGRATIONS = (
    Migration(1, "compute library", """
        CREATE TABLE artifacts (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL,
            summary TEXT NOT NULL, math_spec TEXT NOT NULL, engine TEXT NOT NULL,
            tags_json TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            last_verified_at REAL, last_verified_ok INTEGER, last_verified_summary TEXT
        );
        CREATE VIRTUAL TABLE artifacts_fts USING fts5(id, title, category, summary, math_spec, tags_text);
        CREATE TABLE receipts (
            receipt_id TEXT PRIMARY KEY, created_at REAL NOT NULL, kind TEXT NOT NULL,
            input_hash TEXT NOT NULL, artifact_id TEXT NOT NULL,
            request_json TEXT NOT NULL, result_json TEXT NOT NULL
        );
        CREATE INDEX receipts_by_created_at ON receipts(created_at);
        CREATE INDEX receipts_by_artifact ON receipts(artifact_id, created_at);
        CREATE TRIGGER receipts_no_update BEFORE UPDATE ON receipts BEGIN
            SELECT RAISE(ABORT, 'Receipts are immutable.');
        END;
        CREATE TRIGGER receipts_no_delete BEFORE DELETE ON receipts BEGIN
            SELECT RAISE(ABORT, 'Receipts are immutable.');
        END;
        CREATE TRIGGER receipts_no_replace BEFORE INSERT ON receipts
        WHEN EXISTS (SELECT 1 FROM receipts WHERE receipt_id = NEW.receipt_id) BEGIN
            SELECT RAISE(ABORT, 'Receipt ID already exists.');
        END;
        CREATE TABLE artifact_verifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            artifact_id TEXT NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
            checked_at REAL NOT NULL, passed INTEGER NOT NULL,
            engine_version TEXT NOT NULL, details_json TEXT NOT NULL
        );
        CREATE INDEX verifications_by_artifact ON artifact_verifications(artifact_id, checked_at DESC);
    """),
    Migration(2, "compute jobs", """
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY, operation TEXT NOT NULL, engine TEXT NOT NULL,
            status TEXT NOT NULL, phase TEXT NOT NULL, request_json TEXT NOT NULL,
            created_at REAL NOT NULL, started_at REAL, updated_at REAL NOT NULL, finished_at REAL,
            receipt_id TEXT, result_json TEXT, error TEXT, output_tail TEXT NOT NULL DEFAULT '', cancel_reason TEXT, owner TEXT, health_json TEXT
        );
        CREATE INDEX jobs_by_status ON jobs(status, updated_at DESC);
    """),
)


def default_compute_root(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the compute-specific override or the standard local plugin state directory."""
    override = (os.environ if env is None else env).get("MP_COMPUTE_STATE_DIR")
    return Path(os.path.expanduser(override)) if override else plugin_state_dir("compute", env=env)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _filters(prefix: str = "", **fields: str) -> tuple[str, list[str]]:
    columns = [(name, value) for name, value in fields.items() if value]
    return (
        " AND ".join(f"{prefix}{name} = ?" for name, _ in columns) or "1",
        [value for _, value in columns],
    )


def _receipt(row: sqlite3.Row) -> ReceiptRecord:
    fields = dict(row)
    fields["request"] = json.loads(fields.pop("request_json"))
    fields["result"] = json.loads(fields.pop("result_json"))
    return ReceiptRecord.model_validate(fields)


class ReceiptStore:
    """Append and read independent receipt snapshots in the local compute database."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = (default_compute_root() if root is None else Path(root).expanduser()).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        database = self.root / "compute.sqlite3"
        if database.is_symlink():
            raise ValueError("The compute database must not be a symlink.")
        self._store = SqliteStore(database, migrations=_MIGRATIONS)

    def recover_jobs(self) -> None:
        """Fail nonterminal jobs only if their executor no longer holds its lease."""
        owners = self._store.read(lambda conn: conn.execute(
            "SELECT DISTINCT owner FROM jobs WHERE status IN ('queued', 'running')",
        ).fetchall())
        now = time.time()
        for (owner,) in owners:
            def recover(conn: sqlite3.Connection) -> None:
                conn.execute("UPDATE jobs SET status = 'failed', finished_at = ?, updated_at = ?, error = ? "
                             "WHERE owner IS ? AND status IN ('queued', 'running')",
                             (now, now, "Workspace restarted before compute job finished", owner))

            if owner is None:
                self._store.transaction(recover)
                continue
            try:
                with self.job_lease(owner):
                    self._store.transaction(recover)
            except BlockingIOError:
                continue
            (self.root / "job-leases" / owner).unlink(missing_ok=True)

    def job_lease(self, owner: str) -> AbstractContextManager[int]:
        """Hold a private nonblocking file lease for an executor's orphan-recovery identity."""
        if len(owner) != 24 or any(char not in "0123456789abcdef" for char in owner):
            raise ValueError("Invalid compute executor identity")
        return file_lock(self.root / "job-leases" / owner, blocking=False)

    def insert_job(self, row: Mapping[str, Any], request: Mapping[str, Any], owner: str) -> None:
        """Persist a queued job before submitting it to the executor."""
        self._store.transaction(lambda conn: conn.execute(
            "INSERT INTO jobs (job_id, operation, engine, status, phase, request_json, created_at, updated_at, owner) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row["job_id"], row["operation"], row["engine"], row["job_status"], row["phase"],
             _json(dict(request)), row["created_at"], row["updated_at"], owner),
        ))

    def update_job(self, row: Mapping[str, Any]) -> None:
        """Persist executor state without changing the submitted request."""
        result = row["result"]
        self._store.transaction(lambda conn: conn.execute(
            "UPDATE jobs SET status = ?, phase = ?, started_at = ?, updated_at = ?, finished_at = ?, "
            "receipt_id = ?, result_json = ?, error = ?, output_tail = ?, cancel_reason = ?, health_json = ? WHERE job_id = ?",
            (row["job_status"], row["phase"], row["started_at"], row["updated_at"], row["finished_at"],
             row["receipt_id"], _json(result) if result is not None else None, row["error"],
             row["output_tail"], row["cancel_reason"], _json(row["health"]) if "health" in row else None, row["job_id"]),
        ))

    def job_history(self, *, job_id: str = "", status: str = "all", engine: str = "", limit: int = 20,
                    include_result: bool = True) -> list[dict[str, Any]]:
        """Read recent job records without exposing submitted code."""
        where, params = _filters(job_id=job_id, engine=engine, status="" if status == "all" else status)
        result_column = "result_json" if include_result else "NULL"
        rows = self._store.read(lambda conn: conn.execute(
            f"SELECT job_id, operation, engine, status AS job_status, phase, created_at, started_at, "
            f"updated_at, finished_at, receipt_id, {result_column} AS result_json, error, output_tail, cancel_reason, health_json "
            f"FROM jobs WHERE {where} ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (*params, limit),
        ).fetchall())
        records = []
        for row in rows:
            record = dict(row)
            raw = record.pop("result_json")
            record["result"] = json.loads(raw) if raw is not None else None
            health = record.pop("health_json")
            if health is not None:
                record["health"] = json.loads(health)
            records.append(record)
        return records

    def record_receipt(
        self, *, kind: str, request: Mapping[str, Any], result: ComputeResult, artifact_id: str = "",
    ) -> str:
        """Append a new receipt without mutating the caller's result."""
        request_json = _json(dict(request))
        input_hash = sha256_hex(request_json.encode("utf-8"))

        def insert(conn: sqlite3.Connection) -> str:
            for _ in range(8):
                receipt_id = f"rcpt_{secrets.token_hex(8)}"
                if conn.execute("SELECT 1 FROM receipts WHERE receipt_id = ?", (receipt_id,)).fetchone():
                    continue
                snapshot = result.model_copy(update={"receipt_id": receipt_id})
                conn.execute(
                    "INSERT INTO receipts (receipt_id, created_at, kind, input_hash, artifact_id, "
                    "request_json, result_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (receipt_id, time.time(), kind, input_hash, artifact_id, request_json,
                     _json(snapshot.model_dump(mode="json"))),
                )
                return receipt_id
            raise RuntimeError("Could not allocate a unique receipt ID.")

        return self._store.transaction(insert)

    def get_receipt(self, receipt_id: str) -> ReceiptRecord | None:
        """Return a fresh receipt snapshot, or None for an unknown ID."""
        row = self._store.read(lambda conn: conn.execute(
            "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,),
        ).fetchone())
        return None if row is None else _receipt(row)

    def list_receipts(
        self, *, kind: str = "", artifact_id: str = "", limit: int = 50,
    ) -> list[ReceiptRecord]:
        """Return newest receipts first, optionally filtered by kind and artifact ID."""
        where, params = _filters(kind=kind, artifact_id=artifact_id)
        rows = self._store.read(lambda conn: conn.execute(
            f"SELECT * FROM receipts WHERE {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*params, max(0, limit)),
        ).fetchall())
        return [_receipt(row) for row in rows]

    def close(self) -> None:
        """Close the SQLite connection."""
        self._store.close()


def _artifact_metadata(row: sqlite3.Row) -> dict[str, Any]:
    fields = dict(row)
    fields["tags"] = json.loads(fields.pop("tags_json"))
    if fields["last_verified_ok"] is not None:
        fields["last_verified_ok"] = bool(fields["last_verified_ok"])
    return fields


def _index_artifact(conn: sqlite3.Connection, spec: ComputeArtifactSpec, digest: str, now: float) -> None:
    row = conn.execute(
        """
        INSERT INTO artifacts (id, title, category, summary, math_spec, engine, tags_json,
                               spec_sha256, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title, category = excluded.category, summary = excluded.summary,
            math_spec = excluded.math_spec, engine = excluded.engine, tags_json = excluded.tags_json,
            spec_sha256 = excluded.spec_sha256,
            updated_at = CASE WHEN artifacts.spec_sha256 = excluded.spec_sha256 THEN artifacts.updated_at
                              ELSE excluded.updated_at END,
            last_verified_at = CASE WHEN artifacts.spec_sha256 = excluded.spec_sha256 THEN last_verified_at END,
            last_verified_ok = CASE WHEN artifacts.spec_sha256 = excluded.spec_sha256 THEN last_verified_ok END,
            last_verified_summary = CASE WHEN artifacts.spec_sha256 = excluded.spec_sha256
                                         THEN last_verified_summary END
        RETURNING rowid
        """,
        (spec.id, spec.title, spec.category, spec.summary, spec.math_spec, spec.engine,
         _json(spec.tags), digest, now, now),
    ).fetchone()
    conn.execute("DELETE FROM artifacts_fts WHERE rowid = ?", (row[0],))
    conn.execute(
        "INSERT INTO artifacts_fts (rowid, id, title, category, summary, math_spec, tags_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (row[0], spec.id, spec.title, spec.category, spec.summary, spec.math_spec, " ".join(spec.tags)),
    )


def _insert_verification(
    conn: sqlite3.Connection, artifact_id: str, *, passed: bool, engine_version: str,
    details: Mapping[str, Any] | None,
) -> None:
    if not isinstance(passed, bool) or not isinstance(engine_version, str):
        raise ValueError("Verification requires a boolean verdict and a string engine version.")
    values = dict(details) if details is not None else {}
    checked_at = time.time()
    updated = conn.execute(
        "UPDATE artifacts SET last_verified_at = ?, last_verified_ok = ?, last_verified_summary = ? WHERE id = ?",
        (checked_at, passed, str(values.get("summary", "")), artifact_id),
    )
    if not updated.rowcount:
        raise KeyError(artifact_id)
    conn.execute(
        "INSERT INTO artifact_verifications (artifact_id, checked_at, passed, engine_version, details_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (artifact_id, checked_at, passed, engine_version, _json(values)),
    )


class ComputeLibrary(ReceiptStore):
    """Store executable specs as canonical files and index their metadata in SQLite."""

    def __init__(self, root: Path | str | None = None) -> None:
        super().__init__(root)
        self.artifacts_dir = self.root / "artifacts"
        self._catalog_lock = self.root / ".artifacts.lock"
        try:
            self.artifacts_dir.mkdir(exist_ok=True, mode=0o700)
            if self.artifacts_dir.is_symlink():
                raise ValueError("The artifacts directory must not be a symlink.")
        except BaseException:
            self.close()
            raise

    def _artifact_path(self, artifact_id: str) -> Path:
        if not isinstance(artifact_id, str):
            raise ValueError("Artifact ID must be a string.")
        artifact_id = ComputeArtifactSpec._valid_id(artifact_id)
        filename = f"{artifact_id}.json"
        candidate = self.artifacts_dir / filename
        if self.artifacts_dir.is_symlink():
            raise ValueError("The artifacts directory must not be a symlink.")
        path = resolve_within_root(self.artifacts_dir, filename)
        try:
            mode = candidate.lstat().st_mode
        except FileNotFoundError:
            return path
        if not stat.S_ISREG(mode):
            raise ValueError("Artifact paths must be regular files.")
        return path

    def register_artifact(
        self, spec: ComputeArtifactSpec | Mapping[str, Any], *,
        verification: dict[str, Any] | None = None, overwrite: bool = True,
    ) -> dict[str, Any]:
        """Validate and atomically save a spec, then publish its searchable metadata."""
        spec = ComputeArtifactSpec.model_validate(spec.model_dump() if isinstance(spec, ComputeArtifactSpec) else spec)
        payload = _json(spec.model_dump(mode="json")).encode("utf-8")
        digest = sha256_hex(payload)

        def register(conn: sqlite3.Connection) -> dict[str, Any]:
            path = self._artifact_path(spec.id)
            existing = conn.execute("SELECT 1 FROM artifacts WHERE id = ?", (spec.id,)).fetchone()
            if not overwrite and (existing is not None or path.exists()):
                raise FileExistsError(path)
            _index_artifact(conn, spec, digest, time.time())
            if verification is not None:
                details = {key: value for key, value in verification.items()
                           if key not in {"ok", "passed", "engine_version", "details"}}
                details.update(verification.get("details") or {})
                _insert_verification(
                    conn, spec.id, passed=verification.get("passed", verification.get("ok")),
                    engine_version=verification.get("engine_version", ""), details=details,
                )
            row = conn.execute("SELECT last_verified_ok FROM artifacts WHERE id = ?", (spec.id,)).fetchone()
            # Stage SQL before touching the canonical file. Sync can repair the index if commit fails.
            write_file_locked(path, payload, file_mode=0o600, already_locked=True)
            return {
                "id": spec.id, "title": spec.title, "category": spec.category, "engine": spec.engine,
                "spec_sha256": digest, "cases_count": len(spec.cases), "path": str(path),
                "last_verified_ok": None if row[0] is None else bool(row[0]),
            }

        with file_lock(self._catalog_lock):
            return self._store.transaction(register)

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        """Load the canonical spec and latest-first verification history by artifact ID."""
        def read(conn: sqlite3.Connection) -> dict[str, Any] | None:
            path = self._artifact_path(artifact_id)
            try:
                payload = path.read_bytes()
            except FileNotFoundError:
                return None
            spec = ComputeArtifactSpec.model_validate_json(payload)
            if spec.id != path.stem:
                raise ValueError(f"Artifact ID does not match the filename {path.name!r}.")
            digest = sha256_hex(payload)
            row = conn.execute("SELECT * FROM artifacts WHERE id = ?", (spec.id,)).fetchone()
            history = conn.execute(
                "SELECT checked_at, passed, engine_version, details_json FROM artifact_verifications "
                "WHERE artifact_id = ? ORDER BY checked_at DESC, id DESC", (spec.id,),
            ).fetchall()
            return {
                **(_artifact_metadata(row) if row is not None and row["spec_sha256"] == digest else {
                    "last_verified_at": None, "last_verified_ok": None, "last_verified_summary": None,
                }),
                "id": spec.id, "title": spec.title, "category": spec.category, "engine": spec.engine,
                "summary": spec.summary, "math_spec": spec.math_spec, "tags": spec.tags,
                "spec_sha256": digest, "cases_count": len(spec.cases), "path": str(path),
                "spec": spec.model_dump(mode="json"),
                "verification_history": [
                    {"checked_at": entry[0], "passed": bool(entry[1]), "engine_version": entry[2],
                     "details": json.loads(entry[3])} for entry in history
                ],
            }

        with file_lock(self._catalog_lock):
            return self._store.read(read)

    def list_artifacts(
        self, *, category: str = "", engine: str = "", tag: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List indexed artifact metadata, newest revision first."""
        return self.search_artifacts(category=category, engine=engine, tag=tag, limit=limit)

    def search_artifacts(
        self, query: str = "", *, category: str = "", engine: str = "", tag: str = "", limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search indexed terms with a literal substring fallback for mathematical syntax."""
        query = query.strip()
        literal = fts_literal(query)
        if limit <= 0 or (query and literal is None):
            return []
        where, params = _filters("a.", category=category, engine=engine)
        if tag:
            where += " AND EXISTS (SELECT 1 FROM json_each(a.tags_json) WHERE value = ?)"
            params.append(tag)
        newest = "a.updated_at DESC, a.id"
        base = "SELECT a.* FROM artifacts a"
        joined = base + " JOIN artifacts_fts ON artifacts_fts.rowid = a.rowid"

        def search(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            if literal is None:
                return conn.execute(f"{base} WHERE {where} ORDER BY {newest} LIMIT ?", (*params, limit)).fetchall()
            match = " AND ".join(
                token for word in query.split() if any(c.isalnum() for c in word) if (token := fts_literal(word))
            ) or literal
            rows = conn.execute(
                f"{joined} WHERE artifacts_fts MATCH ? AND {where} ORDER BY rank, {newest} LIMIT ?",
                (match, *params, limit),
            ).fetchall()
            # FTS5 ignores operators, so prefer literal hits for punctuation-bearing queries.
            if rows and all(c.isalnum() or c.isspace() for c in query):
                return rows
            escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            columns = ("a.id", "a.title", "a.category", "a.summary", "a.math_spec", "artifacts_fts.tags_text")
            contains = " OR ".join(f"{column} LIKE ? ESCAPE '!'" for column in columns)
            exact_rows = conn.execute(
                f"{joined} WHERE {where} AND ({contains}) ORDER BY {newest} LIMIT ?",
                (*params, *([f"%{escaped}%"] * len(columns)), limit),
            ).fetchall()
            return exact_rows or rows

        return [_artifact_metadata(row) for row in self._store.read(search)]

    def delete_artifact(self, artifact_id: str) -> bool:
        """Delete a spec, its index entries, and its verification history, but not receipts."""
        def delete(conn: sqlite3.Connection) -> bool:
            path = self._artifact_path(artifact_id)
            row = conn.execute("DELETE FROM artifacts WHERE id = ? RETURNING rowid", (path.stem,)).fetchone()
            if row is not None:
                conn.execute("DELETE FROM artifacts_fts WHERE rowid = ?", (row[0],))
            try:
                path.unlink()
            except FileNotFoundError:
                return row is not None
            return True

        with file_lock(self._catalog_lock):
            return self._store.transaction(delete)

    def sync_from_disk(self) -> int:
        """Reconcile the artifact index with canonical JSON files; return the number indexed."""
        def sync(conn: sqlite3.Connection) -> int:
            if self.artifacts_dir.is_symlink():
                raise ValueError("The artifacts directory must not be a symlink.")
            stale_ids = {row[0] for row in conn.execute("SELECT id FROM artifacts")}
            conn.execute("DELETE FROM artifacts_fts")
            paths = sorted(path for path in self.artifacts_dir.iterdir() if path.name.endswith(".json"))
            for candidate in paths:
                path = self._artifact_path(candidate.stem)
                if candidate.name != path.name:
                    raise ValueError(f"Invalid canonical artifact filename {candidate.name!r}.")
                payload = path.read_bytes()
                spec = ComputeArtifactSpec.model_validate_json(payload)
                if spec.id != path.stem:
                    raise ValueError(f"Artifact ID does not match the filename {candidate.name!r}.")
                _index_artifact(conn, spec, sha256_hex(payload), path.stat().st_mtime)
                stale_ids.discard(spec.id)
            conn.executemany("DELETE FROM artifacts WHERE id = ?", ((artifact_id,) for artifact_id in stale_ids))
            return len(paths)

        with file_lock(self._catalog_lock):
            return self._store.transaction(sync)

    def record_verification(
        self, artifact_id: str, *, passed: bool, engine_version: str = "", details: Mapping[str, Any] | None = None,
    ) -> None:
        """Append a verification and update the latest verdict for an indexed artifact."""
        with file_lock(self._catalog_lock):
            path = self._artifact_path(artifact_id)
            self._store.transaction(lambda conn: _insert_verification(
                conn, path.stem, passed=passed, engine_version=engine_version, details=details,
            ))

    def stats(self) -> dict[str, Any]:
        """Count indexed artifacts, current passing verifications, and saved receipts."""
        row = self._store.read(lambda conn: conn.execute(
            "SELECT count(*), count(CASE WHEN last_verified_ok = 1 THEN 1 END), "
            "(SELECT count(*) FROM receipts) FROM artifacts",
        ).fetchone())
        return {"root": str(self.root), "artifact_count": row[0], "verified_artifact_count": row[1],
                "receipt_count": row[2]}
