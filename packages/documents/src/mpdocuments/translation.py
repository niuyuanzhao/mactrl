"""Document-scoped translation cache storing the browser's opaque translation envelopes."""

from __future__ import annotations

import json
import posixpath
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing
from pathlib import Path

from mpcore.sqlite import Migration, SqliteStore

DEFAULT_MAX_BYTES = 200 * 1024 * 1024
MAX_GET_KEYS = 400
MAX_PUT_ITEMS = 400
MAX_PURGE_KEYS = 20_000
_TOUCH_GAP_S = 3600
_MAX_TEXT = 4096
_CHUNK = 500

_MIGRATIONS = (
    Migration(3, "document_scoped_translation_cache", """
        DROP TABLE IF EXISTS translation_alias;
        DROP TABLE IF EXISTS translation_source_generation;
        DROP TABLE IF EXISTS translation_cache;
        CREATE TABLE translation_entry (
            scope TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            t INTEGER NOT NULL,
            PRIMARY KEY (scope, key)
        ) WITHOUT ROWID;
        CREATE INDEX translation_entry_t ON translation_entry(t);
        CREATE TABLE translation_scope (
            scope TEXT PRIMARY KEY NOT NULL,
            generation INTEGER NOT NULL CHECK (typeof(generation) = 'integer' AND generation > 0)
        ) WITHOUT ROWID;
        CREATE TRIGGER translation_entry_added AFTER INSERT ON translation_entry BEGIN
            INSERT INTO translation_scope(scope, generation) VALUES (NEW.scope, 1)
            ON CONFLICT(scope) DO UPDATE SET generation = generation + 1;
        END;
        CREATE TRIGGER translation_entry_removed AFTER DELETE ON translation_entry BEGIN
            INSERT INTO translation_scope(scope, generation) VALUES (OLD.scope, 1)
            ON CONFLICT(scope) DO UPDATE SET generation = generation + 1;
        END;
    """),
    Migration(4, "translation_entry_key_index", """
        CREATE INDEX IF NOT EXISTS translation_entry_key ON translation_entry(key);
    """),
)


def normalize_scope(src: object, *, allow_empty: bool = False) -> str | None:
    """Return the canonical document scope for a client-supplied source path, or None when invalid."""
    if not isinstance(src, str) or len(src) > _MAX_TEXT or "\x00" in src or "\\" in src:
        return None
    if not src:
        return "" if allow_empty else None
    prefix = ""
    raw = src
    if src.startswith("abs:"):
        prefix = "abs:"
        raw = src[4:]
        if not raw.startswith("/"):
            return None
    absolute = raw.startswith("/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    joined = "/".join(parts)
    norm = posixpath.normpath("/" + joined) if absolute else joined
    return f"{prefix}{norm}"


def _clean_keys(keys: Iterable[object], limit: int) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for key in keys:
        if len(out) >= limit:
            break
        if isinstance(key, str) and key and len(key) <= _MAX_TEXT and "\x00" not in key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _envelope_version(value: str) -> tuple[int, int, int] | None:
    """Extract comparable (v, s2v, has_zh) from an envelope; None for plain strings or version-less JSON."""
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(decoded, dict):
        return None
    v, s2v = decoded.get("v"), decoded.get("s2v")
    if type(v) is not int or type(s2v) is not int:
        return None
    zh = decoded.get("zh")
    has_zh = 1 if isinstance(zh, str) and bool(zh.strip()) else 0
    return v, s2v, has_zh


class TranslationCacheStore:
    """Per-document key/value cache with version dominance, LRU touch, capacity eviction, and reconciliation."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        self._path = Path(db_path).absolute()
        self._max_bytes = max_bytes
        self._clock = clock
        self._store: SqliteStore | None = None
        self._closed = False
        self._need_vacuum = False
        self._guard = threading.RLock()

    def _db(self) -> SqliteStore:
        if self._closed:
            raise sqlite3.ProgrammingError("Translation cache is closed.")
        if self._store is None:
            self._store = SqliteStore(self._path, _MIGRATIONS)
        return self._store

    def _absent(self) -> bool:
        return self._store is None and not self._path.exists()

    def get_many(self, scope: str, keys: Iterable[object], *, fallback_any_scope: bool = False) -> dict[str, str]:
        """Return stored envelope strings for one document scope; touch hits older than an hour.

        When ``fallback_any_scope=True`` and ``scope == ''``, keys absent from the empty scope fall back
        to a unique across-scope match (legacy callers without a relative document path) without leaking
        colliding block ids that differ across documents.
        """
        canon = normalize_scope(scope, allow_empty=fallback_any_scope)
        if canon is None:
            raise ValueError("A valid document scope is required.")
        wanted = _clean_keys(keys, MAX_GET_KEYS)
        if not wanted:
            return {}
        now = int(self._clock())

        def tx(conn: sqlite3.Connection) -> dict[str, str]:
            rows = conn.execute(
                "SELECT key, value, t FROM translation_entry WHERE scope=? AND key IN (SELECT value FROM json_each(?))",
                (canon, json.dumps(wanted)),
            ).fetchall()
            hits: dict[str, str] = {row[0]: row[1] for row in rows}
            stale = [(now, canon, row[0]) for row in rows if now - int(row[2] or 0) >= _TOUCH_GAP_S]
            if fallback_any_scope and canon == "":
                missing = [key for key in wanted if key not in hits]
                if missing:
                    extra = conn.execute(
                        "SELECT scope, key, value, t FROM translation_entry "
                        "WHERE scope != '' AND key IN (SELECT value FROM json_each(?))",
                        (json.dumps(missing),),
                    ).fetchall()
                    by_key: dict[str, list[tuple[str, str, int]]] = {}
                    for row_scope, key, value, ts in extra:
                        by_key.setdefault(key, []).append((row_scope, value, int(ts or 0)))
                    for key, matches in by_key.items():
                        # Only surface a cross-scope match when every stored copy agrees on the same payload.
                        if len({val for _, val, _ in matches}) != 1:
                            continue
                        hits[key] = matches[0][1]
                        for row_scope, _, ts in matches:
                            if now - ts >= _TOUCH_GAP_S:
                                stale.append((now, row_scope, key))
            if stale:
                conn.executemany("UPDATE translation_entry SET t=? WHERE scope=? AND key=?", stale)
            return hits

        with self._guard:
            if self._absent():
                return {}
            return self._db().transaction(tx)

    def put_many(self, items: Sequence[tuple[str, str, str]], *, allow_empty_scope: bool = False) -> tuple[int, int]:
        """Store (scope, key, value) items; lower (v, s2v, has_zh) envelopes never overwrite higher ones.

        Returns (accepted, written): accepted counts well-formed items, written excludes rejected downgrades.
        """
        rows: list[tuple[str, str, str]] = []
        for scope, key, value in list(items)[:MAX_PUT_ITEMS]:
            canon = normalize_scope(scope, allow_empty=allow_empty_scope)
            if canon is None:
                continue
            if not isinstance(key, str) or not key or len(key) > _MAX_TEXT or "\x00" in key:
                continue
            if not isinstance(value, str):
                continue
            rows.append((canon, key, value))
        if not rows:
            return 0, 0
        now = int(self._clock())

        def tx(conn: sqlite3.Connection) -> int:
            by_scope: dict[str, list[str]] = {}
            for canon, key, _ in rows:
                by_scope.setdefault(canon, []).append(key)
            existing: dict[tuple[str, str], tuple[int, int, int] | None] = {}
            for canon, keys in by_scope.items():
                unique_keys = list(dict.fromkeys(keys))
                for start in range(0, len(unique_keys), _CHUNK):
                    chunk = unique_keys[start : start + _CHUNK]
                    for k, val in conn.execute(
                        "SELECT key, value FROM translation_entry "
                        "WHERE scope=? AND key IN (SELECT value FROM json_each(?))",
                        (canon, json.dumps(chunk)),
                    ).fetchall():
                        existing[(canon, k)] = _envelope_version(val)
            to_write: dict[tuple[str, str], str] = {}
            written = 0
            for canon, key, value in rows:
                new_ver = _envelope_version(value)
                old_ver = existing.get((canon, key))
                if new_ver is not None and old_ver is not None and new_ver < old_ver:
                    continue
                existing[(canon, key)] = new_ver
                to_write[(canon, key)] = value
                written += 1
            if to_write:
                conn.executemany(
                    "INSERT INTO translation_entry(scope, key, value, t) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(scope, key) DO UPDATE SET value=excluded.value, t=excluded.t",
                    [(canon, key, value, now) for (canon, key), value in to_write.items()],
                )
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            if page_size * page_count > self._max_bytes:
                total = conn.execute("SELECT COUNT(*) FROM translation_entry").fetchone()[0]
                conn.execute(
                    "DELETE FROM translation_entry WHERE (scope, key) IN "
                    "(SELECT scope, key FROM translation_entry ORDER BY t ASC LIMIT ?)",
                    (max(1, total // 4),),
                )
                self._need_vacuum = True
            return written

        with self._guard:
            written = self._db().transaction(tx)
        return len(rows), written

    def replace(
        self,
        scope: str,
        key: str,
        value: str | None,
        *,
        expected: str,
        allow_empty_scope: bool = False,
    ) -> bool:
        """Compare-and-swap one cached entry (or delete when value is None) if its current value equals expected."""
        canon = normalize_scope(scope, allow_empty=allow_empty_scope)
        if canon is None:
            raise ValueError("A valid document scope is required.")
        if not isinstance(key, str) or not key or len(key) > _MAX_TEXT or "\x00" in key:
            raise ValueError("A valid cache key is required.")
        if not isinstance(expected, str) or (value is not None and not isinstance(value, str)):
            raise ValueError("Expected string values for compare-and-swap.")
        now = int(self._clock())

        def tx(conn: sqlite3.Connection) -> bool:
            if value is None:
                cur = conn.execute(
                    "DELETE FROM translation_entry WHERE scope=? AND key=? AND value=?",
                    (canon, key, expected),
                )
            else:
                cur = conn.execute(
                    "UPDATE translation_entry SET value=?, t=? WHERE scope=? AND key=? AND value=?",
                    (value, now, canon, key, expected),
                )
            return cur.rowcount > 0

        with self._guard:
            if self._absent():
                return False
            return self._db().transaction(tx)

    def source_generation(self, scope: str) -> int:
        """Return the scope's membership generation (bumped whenever a key is added or removed; 0 if unseen)."""
        canon = normalize_scope(scope)
        if canon is None:
            raise ValueError("A valid document scope is required.")
        with self._guard:
            if self._absent():
                return 0
            row = self._db().read(lambda conn: conn.execute(
                "SELECT generation FROM translation_scope WHERE scope=?", (canon,)
            ).fetchone())
        return int(row[0]) if row is not None else 0

    def purge(self, scope: str, keys: Iterable[object] = ()) -> int:
        """Delete every entry of one document scope, including any explicitly listed keys of that scope."""
        canon = normalize_scope(scope)
        if canon is None:
            raise ValueError("A valid document scope is required.")
        extra = _clean_keys(keys, MAX_PURGE_KEYS)

        def tx(conn: sqlite3.Connection) -> int:
            deleted = conn.execute("DELETE FROM translation_entry WHERE scope=?", (canon,)).rowcount
            for start in range(0, len(extra), _CHUNK):
                deleted += conn.execute(
                    "DELETE FROM translation_entry WHERE scope IN (?, '') AND key IN (SELECT value FROM json_each(?))",
                    (canon, json.dumps(extra[start:start + _CHUNK])),
                ).rowcount
            return deleted

        with self._guard:
            if self._absent():
                return 0
            return self._db().transaction(tx)

    def reconcile(self, scope: str, keys: Iterable[object], *, expected_generation: int | None = None) -> int:
        """Delete entries of one scope absent from the client's complete current key set (empty set is refused).

        With expected_generation, nothing is deleted when the scope's membership changed since the client's scan.
        """
        canon = normalize_scope(scope)
        if canon is None:
            raise ValueError("A valid document scope is required.")
        live = _clean_keys(keys, 10 * MAX_PURGE_KEYS)
        if not live:
            raise ValueError("Reconciliation requires a nonempty key set.")
        if expected_generation is not None and (type(expected_generation) is not int or expected_generation < 0):
            raise ValueError("expected_generation must be a non-negative integer")

        def tx(conn: sqlite3.Connection) -> int:
            if expected_generation is not None:
                row = conn.execute("SELECT generation FROM translation_scope WHERE scope=?", (canon,)).fetchone()
                if (int(row[0]) if row is not None else 0) != expected_generation:
                    return 0
            return conn.execute(
                "DELETE FROM translation_entry WHERE scope=? AND key NOT IN (SELECT value FROM json_each(?))",
                (canon, json.dumps(live)),
            ).rowcount

        with self._guard:
            if self._absent():
                return 0
            return self._db().transaction(tx)

    def sweep_missing_sources(self, exists: Callable[[str], bool]) -> int:
        """Delete entries whose document scope no longer exists according to a metadata-only predicate."""
        with self._guard:
            if self._absent():
                return 0
            observed = self._db().read(
                lambda conn: conn.execute(
                    "SELECT e.scope, COALESCE(s.generation, 0), MAX(e.t) "
                    "FROM translation_entry e LEFT JOIN translation_scope s ON s.scope = e.scope "
                    "WHERE e.scope != '' GROUP BY e.scope"
                ).fetchall()
            )
        gone = [(row[0], int(row[1]), int(row[2] or 0)) for row in observed if not exists(row[0])]
        if not gone:
            return 0

        def tx(conn: sqlite3.Connection) -> int:
            removed_scopes = 0
            for scope, expected_gen, expected_max_t in gone:
                cur = conn.execute(
                    "SELECT COALESCE(s.generation, 0), MAX(e.t) "
                    "FROM translation_entry e LEFT JOIN translation_scope s ON s.scope = e.scope "
                    "WHERE e.scope = ?",
                    (scope,),
                ).fetchone()
                if cur is None or cur[1] is None:
                    continue
                if int(cur[0]) != expected_gen or int(cur[1]) != expected_max_t:
                    continue
                conn.execute("DELETE FROM translation_entry WHERE scope=?", (scope,))
                removed_scopes += 1
            return removed_scopes

        with self._guard:
            return self._db().transaction(tx)

    def vacuum_if_needed(self) -> bool:
        """Run a deferred VACUUM after capacity eviction; returns True when one ran."""
        with self._guard:
            if not self._need_vacuum or self._store is None:
                return False
            self._need_vacuum = False
            self._store.read(lambda conn: conn.execute("VACUUM"))
            return True

    def import_legacy(self, legacy_db: Path | str, *, dry_run: bool = False) -> int:
        """Copy rows from a legacy flat ``tr(k, v, t, src)`` database without downgrades.

        Rows with ``src == ''`` or NULL are preserved under the empty scope so unscoped legacy translations
        remain readable via unscoped lookups. With ``dry_run=True``, count eligible rows without writing.
        """
        uri = Path(legacy_db).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(
                "SELECT COALESCE(src, ''), k, v FROM tr WHERE typeof(k)='text' AND typeof(v)='text'"
            ).fetchall()
        eligible: list[tuple[str, str, str]] = []
        for raw_src, key, value in rows:
            src = raw_src if isinstance(raw_src, str) else ""
            canon = normalize_scope(src, allow_empty=True)
            if canon is None or not key or len(key) > _MAX_TEXT or "\x00" in key:
                continue
            eligible.append((canon, key, value))
        if dry_run:
            return len(eligible)
        imported = 0
        for start in range(0, len(eligible), MAX_PUT_ITEMS):
            _, written = self.put_many(eligible[start:start + MAX_PUT_ITEMS], allow_empty_scope=True)
            imported += written
        return imported

    def close(self) -> None:
        """Close the writable connection, if one was opened."""
        with self._guard:
            if self._store is not None:
                self._store.close()
                self._store = None
            self._closed = True
