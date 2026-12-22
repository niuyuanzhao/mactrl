"""Transactional reading progress, shared preview tabs, and content-keyed document identity."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from mpcore.cache import WorkPool
from mpcore.fs import SF_DATALESS, resolve_within_root, stat_passive
from mpcore.scoped_fs import open_scoped_regular
from mpcore.sqlite import Migration, SqliteStore
from mpcore.watch import WatchHub, WatchSubscription

from mpworkspace.config import WorkspaceConfig
from mpworkspace.files import _format_stat_meta, _inspect
from mpworkspace.ui_text import ui_text

_OPEN_LIMIT = 64
_OP_LIMIT = 256
POSITION_LIMIT_BYTES = 4096
DOCUMENT_HASH_MAX_BYTES = 512 * 1024 * 1024
READING_DB_NAME = "reading.sqlite3"
CONTENT_KEY_PREFIX = "sha256:"
_LEGACY_ITEM_FIELDS = ("id", "rel", "name", "abs", "ord", "rev", "opened_at", "updated_at")
_DIGEST_MEMO_LIMIT = 512
_HASH_WAIT_TIMEOUT = 30
_IO_TIMEOUT = 15
_SCHEMA = Migration(
    1,
    "reading state",
    """
    CREATE TABLE reading_progress (
        doc_key TEXT PRIMARY KEY,
        pos TEXT NOT NULL,
        t INTEGER NOT NULL,
        ver TEXT
    );
    CREATE TABLE preview_open (
        id TEXT PRIMARY KEY,
        rel TEXT NOT NULL UNIQUE,
        doc_key TEXT NOT NULL,
        name TEXT NOT NULL,
        is_abs INTEGER NOT NULL DEFAULT 0,
        rev INTEGER NOT NULL,
        ord INTEGER NOT NULL,
        opened_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        closed INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX preview_open_order ON preview_open(closed, ord);
    CREATE TABLE preview_open_meta (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        rev INTEGER NOT NULL,
        last_ms INTEGER NOT NULL
    );
    INSERT INTO preview_open_meta VALUES (1, 0, 0);
    CREATE TABLE op_dedup (
        seq INTEGER PRIMARY KEY,
        op_id TEXT NOT NULL UNIQUE,
        result TEXT NOT NULL
    );
    """,
)
# A path keeps a link to the document key it last wrote, so a rebuilt copy whose content
# changed together with its siblings still finds the position recorded under the old content.
_DOCUMENT_SCHEMA = Migration(
    2,
    "document links and read pointer",
    """
    CREATE TABLE reading_doc_link (
        rel TEXT PRIMARY KEY,
        doc_key TEXT NOT NULL,
        t INTEGER NOT NULL
    );
    CREATE INDEX reading_doc_link_t ON reading_doc_link(t);
    CREATE INDEX reading_progress_t ON reading_progress(t);
    CREATE TABLE reading_pointer (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        rel TEXT NOT NULL,
        name TEXT NOT NULL,
        t INTEGER NOT NULL
    );
    """,
)
# Replayed open-list operations answer with their original HTTP status, including refusals.
_OP_STATUS_SCHEMA = Migration(
    3,
    "operation replay status",
    "ALTER TABLE op_dedup ADD COLUMN status INTEGER NOT NULL DEFAULT 200;",
)
READING_MIGRATIONS = (_SCHEMA, _DOCUMENT_SCHEMA, _OP_STATUS_SCHEMA)

_Result = dict[str, Any]
_Reply = tuple[int, _Result, _Result | None]


def canonical_path(root: Path, rel: object, *, abs_flag: bool, allow_abs: bool) -> tuple[Path, str, bool]:
    """Resolve a wire path to (real path, storage key, is_abs); raise ValueError when it is not admissible.

    Relative paths must stay inside ``root`` (already resolved) after following symlinks and are keyed
    by their real root-relative POSIX path. ``abs:/path`` or ``abs_flag`` paths need ``allow_abs`` and
    are keyed ``abs:<real path>``.
    """
    _text(rel, "rel")
    assert isinstance(rel, str)
    prefixed = rel.startswith("abs:")
    if abs_flag or prefixed:
        if not allow_abs:
            raise ValueError("Absolute preview paths are disabled.")
        raw = rel[4:] if prefixed else rel
        if not raw.startswith("/"):
            raise ValueError("Absolute preview paths must start with '/'.")
        resolved = Path(raw).resolve()
        return resolved, f"abs:{resolved}", True
    path = resolve_within_root(root, rel)
    return path, path.relative_to(root).as_posix(), False


def _legacy_item(item: _Result) -> _Result:
    return {key: item[key] for key in _LEGACY_ITEM_FIELDS}


def _bad_request(detail: str | None = None) -> _Result:
    body: _Result = {"ok": False, "error": "bad_request"}
    if detail is not None:
        body["detail"] = detail
    return body


def _open_list_event(state: _Result, action: str, item_id: str) -> _Result:
    items = [_legacy_item(item) for item in state["items"]]
    return {"kind": "open_list", "rev": state["rev"], "action": action, "id": item_id, "items": items}


@dataclass(frozen=True)
class _Document:
    """Canonical path key, passive metadata tokens, and the optional content identity of one file."""

    rel: str
    path: Path
    status: str
    ver: str | None
    meta: str | None
    size: int | None
    doc: str | None = None
    doc_key: str | None = None


def _snapshot(conn: sqlite3.Connection) -> _Result:
    # Activity is the newest of the tab's own change, its linked position row, and the last
    # position this path itself wrote (the legacy per-path read_pos timestamp).
    rows = conn.execute(
        """
        SELECT m.rev AS list_rev, f.*, p.pos, p.t, p.ver, l.t AS link_t
        FROM preview_open_meta m
        LEFT JOIN preview_open f ON f.closed = 0
        LEFT JOIN reading_progress p ON p.doc_key = f.doc_key
        LEFT JOIN reading_doc_link l ON l.rel = f.rel
        ORDER BY f.ord, f.opened_at
        """
    ).fetchall()
    items = []
    activity: dict[str, int] = {}
    for row in rows:
        if row["id"] is None:
            continue
        item = {key: row[key] for key in ("id", "rel", "doc_key", "name", "rev", "ord", "opened_at", "updated_at")}
        item.update(abs=bool(row["is_abs"]), read_pos=_position(row))
        activity[item["id"]] = max(row["updated_at"], row["t"] or 0, row["link_t"] or 0)
        items.append(item)
    active = max(items, key=lambda item: (activity[item["id"]], item["ord"]), default=None)
    active_rev = activity[active["id"]] if active else 0
    return {
        "ok": True,
        "rev": rows[0]["list_rev"],
        "active_rev": active_rev,
        "last_active_id": active["id"] if active else None,
        "items": items,
    }


def _position(row: sqlite3.Row | None, *, doc_key: str | None = None) -> _Result | None:
    if row is None or row["t"] is None:
        return None
    result: _Result = {"pos": json.loads(row["pos"]), "t": row["t"], "ver": row["ver"]}
    if doc_key is not None:
        result["doc"] = doc_key
        result["doc_key"] = doc_key
    return result


def _next_ms(conn: sqlite3.Connection, *, now_ms: int | None = None, increment_list: bool = False) -> int:
    clock_ms = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    row = conn.execute(
        """
        UPDATE preview_open_meta SET last_ms = max(?, last_ms + 1), rev = rev + ?
        WHERE singleton = 1 RETURNING last_ms
        """,
        (clock_ms, int(increment_list)),
    ).fetchone()
    return int(row[0])


def _tab_id(rel: str) -> str:
    return hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16]


def _text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError(f"{field} must be nonempty text without NUL bytes.")
    value.encode("utf-8")


def _utf8(value: str) -> bool:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _int_opt(value: object, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int:
        raise ValueError(f"{field} must be an integer.")
    return value


def _progress(conn: sqlite3.Connection, doc_key: str, *, include_doc: bool = False) -> _Result | None:
    row = conn.execute("SELECT pos, t, ver FROM reading_progress WHERE doc_key = ?", (doc_key,)).fetchone()
    return _position(row, doc_key=doc_key if include_doc else None)


def _label(name: object, fallback: str) -> str:
    try:
        _text(name, "name")
    except ValueError:
        return fallback
    assert isinstance(name, str)
    return name


def _encode_position(pos: object) -> str:
    if not isinstance(pos, dict):
        raise ValueError("pos must be a JSON object.")
    try:
        encoded = json.dumps(pos, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
    except (TypeError, RecursionError) as exc:
        raise ValueError("pos must contain valid JSON.") from exc
    if size > POSITION_LIMIT_BYTES:
        raise ValueError("pos exceeds the reading-position size limit.")
    return encoded


def _shared_position(current: _Result | None) -> _Result:
    return {"pos": current["pos"] if current else None, "t": current["t"] if current else 0}


def _link(conn: sqlite3.Connection, rel: str, doc_key: str, t: int) -> None:
    conn.execute(
        """
        INSERT INTO reading_doc_link(rel, doc_key, t) VALUES (?, ?, ?)
        ON CONFLICT(rel) DO UPDATE SET doc_key = excluded.doc_key, t = excluded.t
        """,
        (rel, doc_key, t),
    )


def _document_group(conn: sqlite3.Connection, document: _Document, *, adopt: bool) -> tuple[str, _Result | None]:
    """Return the write key and the newest position shared by this path and its byte-identical copies.

    The group is the row this path last wrote (or the bare path key) plus the row of its current
    content. With ``adopt``, a position known only under the path's old key is copied under the
    content key, so another copy opened later finds it.
    """
    row = conn.execute("SELECT doc_key FROM reading_doc_link WHERE rel = ?", (document.rel,)).fetchone()
    own_key = row["doc_key"] if row is not None else document.rel
    own = _progress(conn, own_key)
    content_key = document.doc_key
    if content_key is None or content_key == own_key:
        return own_key, own
    shared = _progress(conn, content_key)
    if adopt and shared is None and own is not None:
        conn.execute(
            "INSERT INTO reading_progress(doc_key, pos, t, ver) SELECT ?, pos, t, ver FROM reading_progress WHERE doc_key = ?",
            (content_key, own_key),
        )
        _link(conn, document.rel, content_key, own["t"])
        return content_key, own
    candidates = [entry for entry in (own, shared) if entry is not None]
    return content_key, max(candidates, key=lambda entry: entry["t"], default=None)


def _cas_write(
    conn: sqlite3.Connection,
    current: _Result | None,
    doc_key: str,
    encoded: str,
    *,
    base: int | None,
    ver: str | None,
    conflict: bool,
    now_ms: int | None = None,
) -> _Result | None:
    """Write one progress row unless a source conflict or a base other than the current timestamp loses."""
    if conflict or (base is not None and current is not None and base != current["t"]):
        return None
    now = _next_ms(conn, now_ms=now_ms)
    stored_ver = conn.execute(
        """
        INSERT INTO reading_progress(doc_key, pos, t, ver) VALUES (?, ?, ?, ?)
        ON CONFLICT(doc_key) DO UPDATE SET pos = excluded.pos, t = excluded.t,
            ver = coalesce(excluded.ver, reading_progress.ver)
        RETURNING ver
        """,
        (doc_key, encoded, now, ver),
    ).fetchone()[0]
    return {"pos": json.loads(encoded), "t": now, "ver": stored_ver}


def _hash_regular(path: Path, meta: str) -> str | None:
    """SHA-256 a regular file while its opened descriptor still matches the observed metadata token."""
    try:
        fd = open_scoped_regular(path)
    except (FileNotFoundError, ValueError):
        return None
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(fd)
        if getattr(before, "st_flags", 0) & SF_DATALESS or _format_stat_meta(before) != meta:
            return None
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if _format_stat_meta(os.fstat(fd)) != meta:
            return None
    return digest


class ReadingService:
    """Own one durable reading database and a loop-local change feed."""

    def __init__(self, config: WorkspaceConfig, *, allow_abs: bool = False) -> None:
        self._root = config.docs_root.resolve()
        self._allow_abs = bool(allow_abs)
        self._store = SqliteStore(config.state_dir / READING_DB_NAME, READING_MIGRATIONS)
        self._pool = WorkPool(max_workers=1)
        # Path resolution and content hashing never queue behind (or block) the SQLite worker.
        self._files = WorkPool(max_workers=2)
        self._digests: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._hashing: dict[tuple[str, str], asyncio.Future[str | None]] = {}
        self.watch = WatchHub(replay_capacity=256, queue_capacity=128, on_overflow="resync")

    async def list_open(self) -> _Result:
        """Read preview tabs and their activity-derived selection without modifying state."""
        return await self._pool.submit(self._store.read, _snapshot, timeout=_IO_TIMEOUT)

    async def change_open_list(self, payload: _Result, *, allow_abs: bool = False) -> tuple[int, _Result]:
        """Apply one open-list action (``open`` or ``close``) and return (HTTP status, JSON body).

        A nonempty string ``op_id`` replays the stored outcome of an earlier request with the same id,
        refusals included, and refreshes its place among the newest 256 remembered operations.
        """
        if not isinstance(payload, dict):
            raise ValueError("The open-list request must be a JSON object.")
        op_id = payload.get("op_id")
        if not isinstance(op_id, str) or not op_id or not _utf8(op_id):
            op_id = None

        def transaction(conn: sqlite3.Connection) -> tuple[tuple[int, _Result], _Result | None]:
            if op_id is not None:
                hit = conn.execute("SELECT status, result FROM op_dedup WHERE op_id = ?", (op_id,)).fetchone()
                if hit is not None:
                    conn.execute(
                        "UPDATE op_dedup SET seq = (SELECT max(seq) FROM op_dedup) + 1 WHERE op_id = ?", (op_id,),
                    )
                    return (hit["status"], json.loads(hit["result"])), None
            action = payload.get("action")
            try:
                if action == "open":
                    status, body, event = self._open_tab(conn, payload, allow_abs)
                elif action == "close":
                    status, body, event = self._close_tab(conn, payload, allow_abs)
                else:
                    status, body, event = 400, _bad_request("action"), None
            except UnicodeError:
                status, body, event = 400, _bad_request(), None
            if op_id is not None:
                conn.execute(
                    "INSERT INTO op_dedup(op_id, status, result) VALUES (?, ?, ?)", (op_id, status, json.dumps(body)),
                )
                conn.execute(
                    "DELETE FROM op_dedup WHERE seq <= (SELECT seq FROM op_dedup ORDER BY seq DESC LIMIT 1 OFFSET ?)",
                    (_OP_LIMIT,),
                )
            return (status, body), event

        return await self._mutate(transaction)

    def _open_tab(self, conn: sqlite3.Connection, payload: _Result, allow_abs: bool) -> _Reply:
        try:
            path, key, is_abs = canonical_path(
                self._root, payload.get("rel"), abs_flag=bool(payload.get("abs")), allow_abs=allow_abs,
            )
            self._require_regular(path)
        except ValueError:
            return 400, _bad_request("rel"), None
        doc_key = payload.get("doc_key")
        if doc_key is not None:
            try:
                _text(doc_key, "doc_key")
            except ValueError:
                return 400, _bad_request("doc_key"), None
        item_id = _tab_id(key)
        row = conn.execute("SELECT * FROM preview_open WHERE rel = ?", (key,)).fetchone()
        name = payload.get("name")
        if not isinstance(name, str):
            name = row["name"] if row is not None else os.path.basename(key)
        name.encode("utf-8")
        linked_doc = doc_key if doc_key is not None else (row["doc_key"] if row is not None else key)
        active = row is not None and not row["closed"]
        if active and row["name"] == name and row["doc_key"] == linked_doc:
            state = _snapshot(conn)
            return 200, {**state, "item": next(item for item in state["items"] if item["id"] == item_id)}, None
        open_count = conn.execute("SELECT count(*) FROM preview_open WHERE closed = 0").fetchone()[0]
        if not active and open_count >= _OPEN_LIMIT:
            detail = ui_text("read.too_many_open", limit=_OPEN_LIMIT)
            return 400, {"ok": False, "error": "too_many_open", "detail": detail}, None
        now = _next_ms(conn, increment_list=True)
        if active:
            conn.execute(
                "UPDATE preview_open SET doc_key = ?, name = ?, rev = rev + 1, updated_at = ? WHERE id = ?",
                (linked_doc, name, now, item_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO preview_open(id, rel, doc_key, name, is_abs, rev, ord, opened_at, updated_at)
                SELECT ?, ?, ?, ?, ?, 1, coalesce(max(ord), 0) + 1, ?, ? FROM preview_open WHERE true
                ON CONFLICT(rel) DO UPDATE SET doc_key = excluded.doc_key, name = excluded.name,
                    is_abs = excluded.is_abs, rev = preview_open.rev + 1, ord = excluded.ord,
                    opened_at = excluded.opened_at, updated_at = excluded.updated_at, closed = 0
                """,
                (item_id, key, linked_doc, name, int(is_abs), now, now),
            )
        state = _snapshot(conn)
        state["item"] = next(item for item in state["items"] if item["id"] == item_id)
        return 200, state, _open_list_event(state, "open", item_id)

    def _close_tab(self, conn: sqlite3.Connection, payload: _Result, allow_abs: bool) -> _Reply:
        item_id = payload.get("id")
        if not isinstance(item_id, str) or not item_id:
            try:
                key = canonical_path(
                    self._root, payload.get("rel"), abs_flag=bool(payload.get("abs")), allow_abs=allow_abs,
                )[1]
            except ValueError:
                return 400, _bad_request("id|rel"), None
            item_id = _tab_id(key)
        if_rev = payload.get("if_rev")
        if "if_rev" in payload and type(if_rev) is not int:
            return 400, _bad_request("if_rev"), None
        row = conn.execute("SELECT rel, rev, closed FROM preview_open WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return 400, {"ok": False, "error": "not_found"}, None
        if if_rev is not None and if_rev != row["rev"]:
            return 200, {**_snapshot(conn), "ok": False, "stale": True}, None
        changed = not row["closed"]
        if changed:
            conn.execute(
                "UPDATE preview_open SET closed = 1, rev = rev + 1, updated_at = ? WHERE id = ?",
                (_next_ms(conn, increment_list=True), item_id),
            )
        # Closing a tab also forgets it as the last-opened document.
        conn.execute("DELETE FROM reading_pointer WHERE rel = ?", (row["rel"],))
        state = {**_snapshot(conn), "closed_id": item_id}
        return 200, state, (_open_list_event(state, "close", item_id) if changed else None)

    async def get_progress(self, doc_key: str) -> _Result | None:
        """Read the saved position, timestamp and version for a document key, if any."""
        _text(doc_key, "doc_key")
        return await self._pool.submit(
            self._store.read, lambda conn: _progress(conn, doc_key, include_doc=True), timeout=_IO_TIMEOUT,
        )

    async def _commit_position(
        self, *, prepare: Callable[[sqlite3.Connection], tuple[str, _Result | None, bool]],
        encoded: str, base: int | None, ver: str | None, now_ms: int | None,
        on_stale: Callable[[str, _Result | None, bool], _Result],
        on_written: Callable[[sqlite3.Connection, str, _Result], tuple[_Result, _Result]],
    ) -> _Result:
        def tx(conn: sqlite3.Connection) -> tuple[_Result, _Result | None]:
            key, cur, conflict = prepare(conn)
            written = _cas_write(conn, cur, key, encoded, base=base, ver=ver, conflict=conflict, now_ms=now_ms)
            return (on_stale(key, cur, conflict), None) if written is None else on_written(conn, key, written)
        return await self._mutate(tx)

    async def save_progress(
        self, doc_key: str, pos: _Result, base: int | None = None, ver: str | None = None, now_ms: int | None = None,
    ) -> _Result:
        """Save a JSON position unless a version or timestamp conflict wins."""
        _text(doc_key, "doc_key")
        expected_base, clock_ms = _int_opt(base, "base"), _int_opt(now_ms, "now_ms")
        if ver is not None:
            _text(ver, "ver")

        def prepare(conn: sqlite3.Connection) -> tuple[str, _Result | None, bool]:
            cur = _progress(conn, doc_key)
            return doc_key, cur, bool(ver is not None and cur is not None and cur["ver"] is not None and ver != cur["ver"])

        return await self._commit_position(
            prepare=prepare, encoded=_encode_position(pos), base=expected_base, ver=ver, now_ms=clock_ms,
            on_stale=lambda k, cur, c: {"ok": False, "stale": True, "doc_key": k, **cur, **({"version_mismatch": True} if c else {})},
            on_written=lambda _c, k, w: ({"ok": True, "doc_key": k, **w}, {"kind": "read_pos", "doc_key": k, **w}),
        )

    async def open_document(
        self,
        rel: str,
        *,
        name: str | None = None,
        abs_flag: bool = False,
        allow_abs: bool = False,
        set_pointer: bool = True,
    ) -> _Result:
        """Return the shared position and source tokens of a file, optionally recording it as last opened."""
        document = await self._identify(rel, abs_flag=abs_flag, allow_abs=allow_abs)
        label = _label(name, document.rel)

        def transaction(conn: sqlite3.Connection) -> tuple[_Result, None]:
            if set_pointer:
                conn.execute(
                    """
                    INSERT INTO reading_pointer(singleton, rel, name, t) VALUES (1, ?, ?, ?)
                    ON CONFLICT(singleton) DO UPDATE SET rel = excluded.rel, name = excluded.name, t = excluded.t
                    """,
                    (document.rel, label, _next_ms(conn)),
                )
            current = _document_group(conn, document, adopt=True)[1]
            return {**_shared_position(current), "doc": document.doc, "ver": document.ver, "meta": document.meta}, None

        return await self._mutate(transaction)

    async def save_document(
        self,
        rel: str,
        pos: _Result,
        *,
        base: int | None = None,
        doc: str | None = None,
        ver: str | None = None,
        abs_flag: bool = False,
        allow_abs: bool = False,
    ) -> _Result:
        """Save a file position under copy-group CAS; a stale base or a changed source returns the winner."""
        encoded = _encode_position(pos)
        expected_base = _int_opt(base, "base")
        for value, field in ((doc, "doc"), (ver, "ver")):
            if value is not None:
                _text(value, field)
        document = await self._identify(rel, abs_flag=abs_flag, allow_abs=allow_abs)
        # The content identity decides when both sides know it; otherwise the source version does.
        doc_match = doc is not None and doc == document.doc
        mismatch = (doc is not None and document.doc is not None and not doc_match) or (
            not doc_match and ver is not None and document.ver is not None and ver != document.ver
        )

        def on_stale(_key: str, current: _Result | None, conflict: bool) -> _Result:
            result = {"ok": True, "stale": True, **_shared_position(current), "doc": document.doc}
            if conflict:
                result.update(version_mismatch=True, ver=document.ver)
            return result

        def on_written(conn: sqlite3.Connection, doc_key: str, written: _Result) -> tuple[_Result, _Result]:
            _link(conn, document.rel, doc_key, written["t"])
            event = {"kind": "pos", "rel": document.rel, "t": written["t"], "doc": document.doc, "pos": written["pos"]}
            return {"ok": True, "t": written["t"], "doc": document.doc}, event

        return await self._commit_position(
            prepare=lambda conn: (*_document_group(conn, document, adopt=False), mismatch),
            encoded=encoded, base=expected_base, ver=None, now_ms=None,
            on_stale=on_stale, on_written=on_written,
        )

    async def clear_pointer(self, if_rel: str | None = None, *, allow_abs: bool = False) -> None:
        """Forget the last-opened file, or only when it is still if_rel; positions are kept."""
        if if_rel is not None:
            _text(if_rel, "if_rel")

        def transaction(conn: sqlite3.Connection) -> tuple[None, None]:
            if if_rel is None:
                conn.execute("DELETE FROM reading_pointer")
                return None, None
            keys = {if_rel}
            try:
                keys.add(self._resolve(if_rel, abs_flag=False, allow_abs=allow_abs)[1])
            except ValueError:
                pass  # An unresolvable path can still equal a stored key verbatim.
            conn.execute(f"DELETE FROM reading_pointer WHERE rel IN ({','.join('?' * len(keys))})", tuple(keys))
            return None, None

        await self._mutate(transaction)

    async def last_document(self, *, allow_abs: bool = False) -> _Result:
        """Return the last-opened file with its shared position, clearing a pointer whose file vanished."""

        def read(conn: sqlite3.Connection) -> tuple[str, str, int] | None:
            row = conn.execute("SELECT rel, name, t FROM reading_pointer").fetchone()
            return None if row is None else (row["rel"], row["name"], row["t"])

        pointer = await self._pool.submit(self._store.read, read, timeout=_IO_TIMEOUT)
        if pointer is None:
            return {"rel": None}
        rel, name, set_at = pointer
        if rel.startswith("abs:") and not allow_abs:
            return {"rel": None}
        try:
            document: _Document | None = await self._identify(rel, abs_flag=False, allow_abs=allow_abs)
        except ValueError:
            document = None
        if document is None or document.status == "missing":

            def clear(conn: sqlite3.Connection) -> tuple[_Result, None]:
                # Fenced by the timestamp so a pointer another client set meanwhile survives.
                conn.execute("DELETE FROM reading_pointer WHERE rel = ? AND t = ?", (rel, set_at))
                return {"rel": None}, None

            return await self._mutate(clear)
        found = document

        def load(conn: sqlite3.Connection) -> tuple[_Result, None]:
            current = _document_group(conn, found, adopt=True)[1]
            return {"rel": rel, "name": name, **_shared_position(current), "doc": found.doc}, None

        return await self._mutate(load)

    def sweep_missing(self) -> int:
        """Drop the reading state of files that no longer exist and return how many files it covered.

        Blocking; call off the serving event loop. A path-keyed position, a path's document link and
        the last-opened pointer go when their file is missing or no longer resolvable; a content-keyed
        position goes once no remaining link or open tab refers to it. Only metadata is read, so iCloud
        placeholders are never hydrated, and every delete is fenced on the timestamp observed before
        the file checks so a concurrent save survives. Relative keys are kept while the document root
        itself is unavailable.
        """

        def observe(conn: sqlite3.Connection) -> tuple[list[tuple[str, int]], list[tuple[str, str, int]], tuple | None]:
            paths = conn.execute(
                "SELECT doc_key, t FROM reading_progress WHERE substr(doc_key, 1, ?) != ?",
                (len(CONTENT_KEY_PREFIX), CONTENT_KEY_PREFIX),
            ).fetchall()
            links = conn.execute("SELECT rel, doc_key, t FROM reading_doc_link").fetchall()
            pointer = conn.execute("SELECT rel, t FROM reading_pointer").fetchone()
            return (
                [(row[0], row[1]) for row in paths],
                [(row[0], row[1], row[2]) for row in links],
                None if pointer is None else (pointer[0], pointer[1]),
            )

        paths, links, pointer = self._store.read(observe)
        keys = {key for key, _ in paths} | {rel for rel, _, _ in links} | ({pointer[0]} if pointer else set())
        root_present = self._root.is_dir()
        gone = {key for key in keys if self._vanished(key, root_present=root_present)}
        if not gone:
            return 0

        def drop(conn: sqlite3.Connection) -> int:
            dropped: set[str] = set()
            orphans: set[str] = set()
            for key, t in paths:
                if key in gone and conn.execute(
                    "DELETE FROM reading_progress WHERE doc_key = ? AND t = ?", (key, t),
                ).rowcount:
                    dropped.add(key)
            for rel, doc_key, t in links:
                if rel in gone and conn.execute(
                    "DELETE FROM reading_doc_link WHERE rel = ? AND t = ?", (rel, t),
                ).rowcount:
                    dropped.add(rel)
                    orphans.add(doc_key)
            for doc_key in orphans:
                conn.execute(
                    """
                    DELETE FROM reading_progress WHERE doc_key = ? AND substr(doc_key, 1, ?) = ?
                        AND NOT EXISTS (SELECT 1 FROM reading_doc_link WHERE doc_key = ?)
                        AND NOT EXISTS (SELECT 1 FROM preview_open WHERE closed = 0 AND doc_key = ?)
                    """,
                    (doc_key, len(CONTENT_KEY_PREFIX), CONTENT_KEY_PREFIX, doc_key, doc_key),
                )
            if pointer is not None and pointer[0] in gone:
                conn.execute("DELETE FROM reading_pointer WHERE rel = ? AND t = ?", pointer)
            return len(dropped)

        count = self._store.transaction(drop)
        if count:
            sys.stderr.write(f"[workspace] reading sweep: dropped the state of {count} missing files\n")
        return count

    def _vanished(self, key: str, *, root_present: bool) -> bool:
        try:
            path, _, is_abs = canonical_path(self._root, key, abs_flag=False, allow_abs=True)
        except ValueError:
            return True
        if not is_abs and not root_present:
            return False
        return _inspect(path)[0].status == "missing"

    def subscribe_watch(self, after_seq: int | None = None) -> WatchSubscription:
        """Subscribe on the serving loop, replaying retained events after the cursor."""
        return self.watch.subscribe(after_seq=after_seq)

    def close(self) -> None:
        """Drain admitted jobs and close SQLite; call outside the serving event loop."""
        self._files.shutdown()
        self._pool.shutdown()
        self._store.close()

    async def _identify(self, rel: str, *, abs_flag: bool, allow_abs: bool) -> _Document:
        _text(rel, "rel")
        document = await self._files.submit(self._locate, rel, abs_flag, allow_abs, timeout=_IO_TIMEOUT)
        size = document.size
        if document.status != "ok" or document.meta is None or size is None or not 0 < size <= DOCUMENT_HASH_MAX_BYTES:
            return document
        digest = await self._content_digest(document.path, document.meta)
        if digest is None:
            return document
        return replace(document, doc=digest[:20], doc_key=f"{CONTENT_KEY_PREFIX}{digest}")

    def _locate(self, rel: str, abs_flag: bool, allow_abs: bool) -> _Document:
        path, key, is_abs = self._resolve(rel, abs_flag=abs_flag, allow_abs=allow_abs)
        if is_abs:
            self._require_regular(path)
        info, is_dir = _inspect(path)
        if is_dir or info.status not in ("ok", "dataless"):
            return _Document(key, path, "unknown" if is_dir else info.status, None, None, None)
        return _Document(key, path, info.status, info.ver, info.meta, info.size)

    async def _content_digest(self, path: Path, meta: str) -> str | None:
        """Memoize by (path, metadata token) and join any in-flight hash of the same file version."""
        key = str(path)
        hit = self._digests.get(key)
        if hit is not None and hit[0] == meta:
            self._digests.move_to_end(key)
            return hit[1]
        task = self._hashing.get((key, meta))
        if task is None:
            task = asyncio.ensure_future(self._files.submit(_hash_regular, path, meta))
            self._hashing[(key, meta)] = task
            task.add_done_callback(partial(self._remember_digest, key, meta))
        try:
            return await asyncio.wait_for(asyncio.shield(task), _HASH_WAIT_TIMEOUT)
        except (OSError, TimeoutError) as exc:
            sys.stderr.write(f"[workspace] reading: content identity unavailable, using the path identity: {exc!r}\n")
            return None

    def _remember_digest(self, key: str, meta: str, task: asyncio.Future[str | None]) -> None:
        if self._hashing.get((key, meta)) is task:
            del self._hashing[(key, meta)]
        if task.cancelled() or task.exception() is not None or task.result() is None:
            return
        self._digests[key] = (meta, task.result())
        self._digests.move_to_end(key)
        while len(self._digests) > _DIGEST_MEMO_LIMIT:
            self._digests.popitem(last=False)

    def _resolve(self, rel: str, *, abs_flag: bool, allow_abs: bool | None = None) -> tuple[Path, str, bool]:
        return canonical_path(
            self._root, rel, abs_flag=abs_flag, allow_abs=self._allow_abs if allow_abs is None else allow_abs,
        )

    @staticmethod
    def _require_regular(path: Path) -> None:
        info = stat_passive(path)
        ok = info.status in ("ok", "dataless") and not info.is_dir
        if ok and info.mode is not None:
            ok = stat.S_ISREG(info.mode)
        elif ok:
            try:
                ok = stat.S_ISREG(path.lstat().st_mode)
            except OSError:
                ok = False
        if not ok:
            raise ValueError("The preview path must identify an existing regular file.")

    async def _mutate(self, transaction: Callable[[sqlite3.Connection], tuple[Any, _Result | None]]) -> Any:
        loop = asyncio.get_running_loop()

        def commit() -> Any:
            result, event = self._store.transaction(transaction)
            if event is not None:
                # The single worker queues this callback before starting another commit.
                loop.call_soon_threadsafe(self.watch.publish, event["kind"], deepcopy(event))
            return result

        return await self._pool.submit(commit, timeout=_IO_TIMEOUT)
