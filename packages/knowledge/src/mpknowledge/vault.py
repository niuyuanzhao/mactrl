"""Explicit Markdown publication and a derived, read-only note search port."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

from mpcore.fs import (
    DigestMismatchError, WriteReceipt, _read_all_fd, _verify_digest_precondition,
    _write_all_fd, sha256_hex,
)
from mpcore.sqlite import Migration, SqliteStore
from mpcore.scoped_fs import (
    file_snapshot as _fingerprint,
    fts_literal as _fts_literal,
    open_scoped_directory as _open_directory,
    open_scoped_regular as _open_regular,
    open_scoped_root as _open_root,
    read_scoped_asset as _read_scoped_asset,
    relative_parts as _relative_parts,
)
from mpknowledge.notes import extract_wikilinks, note_meta

_PROFILE = "profile.md"
_ASSETS_DIR = "Assets"
_VAULT_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(png|jpg|jpeg|webp|gif)$", re.I)
_Identity = tuple[int, int]
_Fingerprint = tuple[int, int, int, int, int]
_SCHEMA = """
CREATE TABLE notes (
    rowid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, content TEXT NOT NULL,
    dev INTEGER NOT NULL, ino INTEGER NOT NULL, size INTEGER NOT NULL,
    mtime INTEGER NOT NULL, ctime INTEGER NOT NULL
);
CREATE VIRTUAL TABLE note_search USING fts5(content, content='notes', content_rowid='rowid');
CREATE TRIGGER note_added AFTER INSERT ON notes BEGIN
    INSERT INTO note_search(rowid, content) VALUES (new.rowid, new.content);
END;
CREATE TRIGGER note_removed AFTER DELETE ON notes BEGIN
    INSERT INTO note_search(note_search, rowid, content) VALUES ('delete', old.rowid, old.content);
END;
"""


@dataclass(frozen=True, slots=True)
class Note:
    """Indexed Markdown note identifier and UTF-8 text."""

    id: str
    content: str


@dataclass(frozen=True, slots=True)
class NoteRecord:
    """Immutable indexed note projection with cached digest, preview, metadata, and wikilinks."""

    id: str; content: str; digest: str; preview: str; title: str; category: str; domain: str
    tags: tuple[str, ...]; frontmatter: Mapping[str, Any]; mastery: Any; lean_verified: bool
    updated_at: float; wikilinks: tuple[tuple[str, str], ...]


def _build_note_record(note_id: str, content: str, mtime_ns: int) -> NoteRecord:
    meta = note_meta(note_id, content)
    links, _ = extract_wikilinks(content)
    fm = meta["frontmatter"]
    return NoteRecord(
        note_id, content, sha256_hex(content.encode("utf-8")), content[:240],
        meta["title"], meta["category"], meta["domain"], tuple(meta["tags"]), fm,
        fm.get("mastery", ""), bool(fm.get("lean_verified")), mtime_ns / 1_000_000_000,
        tuple(links),
    )


@dataclass(frozen=True, slots=True)
class NoteMatch:
    note: Note
    score: float


@dataclass(frozen=True, slots=True)
class SyncResult:
    indexed: int
    removed: int


class KnowledgePort(Protocol):
    """Read-only knowledge scope; profile retrieval is not part of note search."""

    def query_notes(
        self, query: str, *, exclude_ids: Iterable[str] = (), limit: int = 20,
    ) -> tuple[NoteMatch, ...]: ...

    def get_note(self, note_id: str) -> Note | None: ...

    def get_profile(self) -> str | None: ...

    def read_vault_asset(self, rel_path: str) -> bytes: ...


def _is_profile(rel_path: str) -> bool:
    return rel_path.casefold() == _PROFILE


def _identity(info: os.stat_result) -> _Identity:
    return info.st_dev, info.st_ino


def _profile_identity(root_fd: int) -> _Identity | None:
    try:
        info = os.stat(_PROFILE, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return _identity(info) if stat.S_ISREG(info.st_mode) else None


def _is_excluded_note(
    root_fd: int, note_id: str, indexed_identity: _Identity, profile: _Identity | None,
) -> bool:
    if _is_profile(note_id) or indexed_identity == profile:
        return True
    if profile is None:
        return False
    # The note may have been replaced with a profile alias since the last sync.
    *parents, name = _relative_parts(note_id)
    try:
        parent_fd = _open_directory(tuple(parents), dir_fd=root_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.ELOOP):
            return True
        raise
    try:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return not stat.S_ISREG(info.st_mode) or _identity(info) == profile
    finally:
        os.close(parent_fd)


def _markdown_files(
    directory_fd: int, prefix: str = "",
) -> Iterator[tuple[str, int, str, _Fingerprint]]:
    # Open a fresh independent Open File Description (not os.dup) so concurrent scans never share
    # a directory read offset on macOS/POSIX.
    scan_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=directory_fd)
    try:
        with os.scandir(scan_fd) as entries:
            for entry in entries:
                name = entry.name
                rel = prefix + name
                if _is_profile(rel):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    child_fd = _open_directory((name,), dir_fd=directory_fd)
                    try:
                        yield from _markdown_files(child_fd, rel + "/")
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(info.st_mode) and Path(name).suffix.lower() == ".md":
                    yield rel, directory_fd, name, _fingerprint(info)
    finally:
        os.close(scan_fd)


def _read_unchanged(fd: int, fingerprint: _Fingerprint) -> bytes:
    if _fingerprint(os.fstat(fd)) != fingerprint:
        raise OSError("Vault file changed before reading; retry the operation")
    content = _read_all_fd(fd)
    if _fingerprint(os.fstat(fd)) != fingerprint:
        raise OSError("Vault file changed during reading; retry the operation")
    return content


@contextmanager
def _note_lock(parent_fd: int, name: str) -> Iterator[None]:
    lock_name = f".{name}.lock"
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(lock_name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            fd = os.open(lock_name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            fd = os.open(lock_name, flags, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Note lock must be a regular, unaliased file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        if _identity(os.stat(lock_name, dir_fd=parent_fd, follow_symlinks=False)) != _identity(info):
            raise OSError("Note lock changed while acquiring it; retry the write")
        yield
    finally:
        os.close(fd)


def _checked_note_version(
    root_fd: int, parent_fd: int, name: str, expected_digest: str | None,
) -> _Fingerprint | None:
    try:
        fd = _open_regular(name, dir_fd=parent_fd)
    except FileNotFoundError:
        _verify_digest_precondition(None, expected_digest)
        return None
    try:
        current = _fingerprint(os.fstat(fd))
        if current[:2] == _profile_identity(root_fd):
            raise ValueError("Profile context is not a writable note")
        if expected_digest is None:
            raise DigestMismatchError("Expected an absent note")
        _verify_digest_precondition(_read_unchanged(fd, current), expected_digest)
        if current[:2] == _profile_identity(root_fd):
            raise ValueError("Profile context is not a writable note")
        return current
    finally:
        os.close(fd)


def _publish_note(
    parent_fd: int, name: str, data: bytes, current: _Fingerprint | None,
) -> int:
    stage = f".note-{secrets.token_hex(16)}.tmp"
    fd = os.open(
        stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd,
    )
    try:
        _write_all_fd(fd, data, error_message="Short write while staging a vault note")
        os.fsync(fd)
        staged_info = os.fstat(fd)
        ino = staged_info.st_ino
        if _identity(os.stat(stage, dir_fd=parent_fd, follow_symlinks=False)) != _identity(staged_info):
            raise OSError("Staged note changed before publication; retry the write")
        if current is None:
            try:
                os.link(stage, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise DigestMismatchError("Expected an absent note") from exc
        else:
            try:
                actual = _fingerprint(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
            except FileNotFoundError:
                actual = None
            if actual != current:
                raise DigestMismatchError("Note changed before publication")
            os.replace(stage, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    finally:
        os.close(fd)
        try:
            os.unlink(stage, dir_fd=parent_fd)
        except FileNotFoundError:
            pass  # A successful replacement moved the staging entry.
    _fsync_directory(parent_fd)
    return ino


def _check_digest_format(expected_digest: str | None) -> None:
    if expected_digest is not None and (
        not isinstance(expected_digest, str) or re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None
    ):
        raise ValueError("expected_digest must be a lowercase SHA-256 digest")


def _note_parts(rel_path: str) -> tuple[str, ...]:
    parts = _relative_parts(rel_path)
    if _is_profile("/".join(parts)) or Path(parts[-1]).suffix.lower() != ".md":
        raise ValueError("Expected a relative Markdown note path outside the profile slot")
    return parts


def _fsync_directory(dir_fd: int) -> None:
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM):
            raise


def _locked_note_snapshot(root_fd: int, parent_fd: int, name: str) -> tuple[_Fingerprint, bytes]:
    """Read an existing regular note (O_NOFOLLOW) while its lock is held; reject profile aliases."""
    fd = _open_regular(name, dir_fd=parent_fd)
    try:
        current = _fingerprint(os.fstat(fd))
        if current[:2] == _profile_identity(root_fd):
            raise ValueError("Profile context is not a writable note")
        data = _read_unchanged(fd, current)
    finally:
        os.close(fd)
    return current, data


def _require_unchanged(parent_fd: int, name: str, current: _Fingerprint, message: str) -> None:
    try:
        actual = _fingerprint(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
    except FileNotFoundError:
        actual = None
    if actual != current:
        raise DigestMismatchError(message)


def _lock_key(parent_fd: int, name: str) -> tuple[int, int, str]:
    info = os.fstat(parent_fd)
    return info.st_dev, info.st_ino, name


def _is_same_inode_case_rename(
    old_parent: int, old_name: str, new_parent: int, new_name: str,
) -> bool:
    """Return True when old and new refer to the exact same regular file via case-only difference."""
    if _identity(os.fstat(old_parent)) != _identity(os.fstat(new_parent)):
        return False
    if old_name.casefold() != new_name.casefold():
        return False
    try:
        old_info = os.stat(old_name, dir_fd=old_parent, follow_symlinks=False)
        new_info = os.stat(new_name, dir_fd=new_parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(old_info.st_mode) and _identity(old_info) == _identity(new_info)


def _locked_rename(
    root_fd: int, old_parent: int, old_name: str, new_parent: int, new_name: str,
    expected_digest: str, content: str | None,
) -> tuple[int, bytes]:
    old_key = _lock_key(old_parent, old_name)
    new_key = _lock_key(new_parent, new_name)
    if old_key == new_key:
        raise ValueError("Use write_note for an in-place note update")
    # On case-insensitive filesystems (APFS), foo.md -> Foo.md maps both lock files and both
    # note paths to one inode. Acquire a single lock, publish in place, and rename without unlink.
    if _is_same_inode_case_rename(old_parent, old_name, new_parent, new_name):
        with _note_lock(old_parent, old_name):
            current, old_data = _locked_note_snapshot(root_fd, old_parent, old_name)
            _verify_digest_precondition(old_data, expected_digest)
            data = old_data if content is None else content.encode("utf-8")
            ino = _publish_note(old_parent, old_name, data, current)
            os.rename(old_name, new_name, src_dir_fd=old_parent, dst_dir_fd=new_parent)
            _fsync_directory(old_parent)
            return ino, data
    # Acquire both note locks in a global order so concurrent renames cannot deadlock.
    ordered = sorted(((old_key, old_parent, old_name), (new_key, new_parent, new_name)), key=lambda item: item[0])
    with ExitStack() as stack:
        for _, parent_fd, name in ordered:
            stack.enter_context(_note_lock(parent_fd, name))
        current, old_data = _locked_note_snapshot(root_fd, old_parent, old_name)
        _verify_digest_precondition(old_data, expected_digest)
        data = old_data if content is None else content.encode("utf-8")
        ino = _publish_note(new_parent, new_name, data, None)
        try:
            _require_unchanged(old_parent, old_name, current, "Note changed before rename")
            os.unlink(old_name, dir_fd=old_parent)
        except BaseException:
            # Roll back the exclusive publication only if it is still our inode.
            try:
                info = os.stat(new_name, dir_fd=new_parent, follow_symlinks=False)
                if info.st_ino == ino:
                    os.unlink(new_name, dir_fd=new_parent)
            except FileNotFoundError:
                pass
            raise
        _fsync_directory(old_parent)
        return ino, data


class KnowledgeVault:
    """Index Markdown separately from explicit vault mutations and profile reads."""

    def __init__(self, vault_root: Path | str, db_path: Path | str) -> None:
        self._root_path = Path(vault_root).absolute()  # Receipt label; never used for vault I/O.
        self._lifecycle = Lock()
        self._sync_lock = Lock()
        self._cache_lock = Lock()
        self._record_cache: dict[str, tuple[_Fingerprint, NoteRecord]] = {}
        self._root_fd: int | None = _open_root(self._root_path)
        try:
            self._store = SqliteStore(db_path, (Migration(1, "knowledge", _SCHEMA),))
        except BaseException:
            os.close(self._root_fd)
            raise

    def _cached_record(self, note_id: str, content: str, fp: _Fingerprint) -> NoteRecord:
        with self._cache_lock:
            cached = self._record_cache.get(note_id)
            if cached is not None and cached[0] == fp:
                return cached[1]
        record = _build_note_record(note_id, content, fp[3])
        with self._cache_lock:
            self._record_cache[note_id] = (fp, record)
        return record

    @contextmanager
    def _pinned_root(self) -> Iterator[int]:
        with self._lifecycle:
            if self._root_fd is None:
                raise ValueError("Knowledge vault is closed")
            fd = os.dup(self._root_fd)
        try:
            yield fd
        finally:
            os.close(fd)

    def sync_from_vault(self) -> SyncResult:
        """Scan pinned vault files outside the SQLite write lock, then commit index updates atomically."""
        with self._sync_lock, self._pinned_root() as root_fd:
            known_before: dict[str, _Fingerprint] = self._store.read(
                lambda conn: {r[0]: tuple(r)[1:] for r in conn.execute("SELECT id, dev, ino, size, mtime, ctime FROM notes")}
            )
            profile = _profile_identity(root_fd)
            seen_ids: set[str] = set()
            updates: list[tuple[str, str, _Fingerprint]] = []
            with closing(_markdown_files(root_fd)) as files:
                for note_id, parent_fd, name, fingerprint in files:
                    if profile is not None and fingerprint[:2] == profile:
                        continue
                    seen_ids.add(note_id)
                    if known_before.get(note_id) == fingerprint:
                        continue
                    fd = _open_regular(name, dir_fd=parent_fd)
                    try:
                        content = _read_unchanged(fd, fingerprint).decode("utf-8")
                    finally:
                        os.close(fd)
                    updates.append((note_id, content, fingerprint))
            if _profile_identity(root_fd) != profile:
                raise OSError("Profile identity changed during indexing; retry vault sync")
            built = [(nid, fp, _build_note_record(nid, content, fp[3])) for nid, content, fp in updates]

            def commit(conn: sqlite3.Connection) -> SyncResult:
                if _profile_identity(root_fd) != profile:
                    raise OSError("Profile identity changed during indexing; retry vault sync")
                current_ids = {row[0] for row in conn.execute("SELECT id FROM notes")}
                for note_id, content, fp in updates:
                    conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
                    conn.execute("INSERT INTO notes (id, content, dev, ino, size, mtime, ctime) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (note_id, content, *fp))
                removed = [nid for nid in current_ids if nid not in seen_ids]
                if removed:
                    conn.executemany("DELETE FROM notes WHERE id = ?", ((nid,) for nid in removed))
                return SyncResult(len(updates), len(removed))

            result = self._store.transaction(commit)
            with self._cache_lock:
                for nid, fp, rec in built:
                    self._record_cache[nid] = (fp, rec)
                for stale in [nid for nid in self._record_cache if nid not in seen_ids]:
                    self._record_cache.pop(stale, None)
            return result

    def query_notes(
        self, query: str, *, exclude_ids: Iterable[str] = (), limit: int = 20,
    ) -> tuple[NoteMatch, ...]:
        if type(limit) is not int or limit < 1:
            raise ValueError("Note query limit must be a positive integer")
        if isinstance(exclude_ids, (str, bytes, bytearray)):
            raise TypeError("exclude_ids must be an iterable of note ID strings")
        try:
            excluded = tuple(exclude_ids)
        except TypeError as exc:
            raise TypeError("exclude_ids must be an iterable of note ID strings") from exc
        for note_id in excluded:
            if not isinstance(note_id, str):
                raise TypeError("Excluded note IDs must be strings")
            if not note_id or "\0" in note_id:
                raise ValueError("Excluded note IDs must be nonempty UTF-8 strings without NUL")
            try:
                note_id.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("Excluded note IDs must be nonempty UTF-8 strings without NUL") from exc
        literal = _fts_literal(query)
        if literal is None:
            return ()
        exclusions = json.dumps(excluded)
        bound = min(limit, 200)

        with self._pinned_root() as root_fd:
            def search(conn: sqlite3.Connection) -> tuple[NoteMatch, ...]:
                profile = _profile_identity(root_fd)
                matches: list[NoteMatch] = []
                with closing(conn.execute(
                    "SELECT id, notes.content, dev, ino, bm25(note_search) AS score FROM note_search "
                    "JOIN notes ON notes.rowid = note_search.rowid "
                    "WHERE note_search MATCH ? AND id NOT IN (SELECT value FROM json_each(?) WHERE type = 'text') "
                    "ORDER BY score, id",
                    (literal, exclusions),
                )) as rows:
                    for row in rows:
                        note_id = row["id"]
                        if not _is_excluded_note(root_fd, note_id, (row["dev"], row["ino"]), profile):
                            matches.append(NoteMatch(Note(note_id, row["content"]), row["score"]))
                        if len(matches) == bound:
                            break
                if _profile_identity(root_fd) != profile:
                    raise OSError("Profile identity changed during note retrieval; retry the query")
                return tuple(matches)

            return self._store.read(search)

    def write_note(
        self, rel_path: str, content: str, *, approved_write: bool,
        expected_digest: str | None = None, if_absent: bool = False,
    ) -> WriteReceipt:
        """Publish approved UTF-8 bytes on an explicit absence or SHA-256 precondition."""
        if approved_write is not True:
            raise PermissionError("Note write requires explicit approval")
        if type(if_absent) is not bool or if_absent == (expected_digest is not None):
            raise ValueError("Exactly one note precondition is required: expected_digest or if_absent=True")
        _check_digest_format(expected_digest)
        *parents, name = parts = _note_parts(rel_path)
        data = content.encode("utf-8")
        with self._pinned_root() as root_fd:
            try:
                try:
                    parent_fd = _open_directory(tuple(parents), dir_fd=root_fd, create=if_absent)
                except FileNotFoundError:
                    _verify_digest_precondition(None, expected_digest)
                    raise
                try:
                    with _note_lock(parent_fd, name):
                        current = _checked_note_version(root_fd, parent_fd, name, expected_digest)
                        ino = _publish_note(parent_fd, name, data, current)
                finally:
                    os.close(parent_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
                    raise ValueError("Note path must contain only real directories and regular files") from exc
                raise
        return WriteReceipt(
            path=str(self._root_path.joinpath(*parts)), digest=sha256_hex(data), bytes_written=len(data),
            ino=ino, mode="create_exclusive" if if_absent else "atomic",
        )

    def delete_note(
        self, rel_path: str, *, approved_delete: bool = False, expected_digest: str | None = None,
    ) -> str:
        """Unlink an approved note under its lock after an optional SHA-256 compare-and-swap."""
        if approved_delete is not True:
            raise PermissionError("Note deletion requires explicit approval")
        _check_digest_format(expected_digest)
        *parents, name = _note_parts(rel_path)
        with self._pinned_root() as root_fd:
            try:
                parent_fd = _open_directory(tuple(parents), dir_fd=root_fd)
                try:
                    with _note_lock(parent_fd, name):
                        current, data = _locked_note_snapshot(root_fd, parent_fd, name)
                        _verify_digest_precondition(data, expected_digest)
                        _require_unchanged(parent_fd, name, current, "Note changed before deletion")
                        os.unlink(name, dir_fd=parent_fd)
                        _fsync_directory(parent_fd)
                finally:
                    os.close(parent_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
                    raise ValueError("Note path must contain only real directories and regular files") from exc
                raise
        return sha256_hex(data)

    def rename_note(
        self, old_rel_path: str, new_rel_path: str, *, expected_digest: str,
        approved_write: bool = False, content: str | None = None,
    ) -> WriteReceipt:
        """Move an approved note to an absent path, optionally replacing content, under both note locks."""
        if approved_write is not True:
            raise PermissionError("Note rename requires explicit approval")
        if expected_digest is None:
            raise ValueError("expected_digest is required to rename a note")
        _check_digest_format(expected_digest)
        if content is not None and not isinstance(content, str):
            raise TypeError("content must be text")
        *old_parents, old_name = old_parts = _note_parts(old_rel_path)
        *new_parents, new_name = new_parts = _note_parts(new_rel_path)
        if old_parts == new_parts:
            raise ValueError("Use write_note for an in-place note update")
        with self._pinned_root() as root_fd:
            try:
                old_parent = _open_directory(tuple(old_parents), dir_fd=root_fd)
                try:
                    new_parent = _open_directory(tuple(new_parents), dir_fd=root_fd, create=True)
                    try:
                        ino, data = _locked_rename(
                            root_fd, old_parent, old_name, new_parent, new_name, expected_digest, content,
                        )
                    finally:
                        os.close(new_parent)
                finally:
                    os.close(old_parent)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
                    raise ValueError("Note path must contain only real directories and regular files") from exc
                raise
        return WriteReceipt(
            path=str(self._root_path.joinpath(*new_parts)), digest=sha256_hex(data), bytes_written=len(data),
            ino=ino, mode="create_exclusive",
        )

    def get_note(self, note_id: str) -> Note | None:
        with self._pinned_root() as root_fd:
            def retrieve(conn: sqlite3.Connection) -> Note | None:
                row = conn.execute("SELECT id, content, dev, ino FROM notes WHERE id = ?", (note_id,)).fetchone()
                if row is None:
                    return None
                profile = _profile_identity(root_fd)
                if _is_excluded_note(root_fd, row["id"], (row["dev"], row["ino"]), profile):
                    return None
                if _profile_identity(root_fd) != profile:
                    raise OSError("Profile identity changed during note retrieval; retry the query")
                return Note(row["id"], row["content"])

            return self._store.read(retrieve)

    def note_snapshot(self, *, check_profile: bool = True) -> tuple[NoteRecord, ...]:
        """Return an immutable snapshot of indexed notes with cached digest, preview, metadata, and links."""
        sql = "SELECT id, content, dev, ino, size, mtime, ctime FROM notes ORDER BY id"
        if not check_profile:
            entries = self._store.read(
                lambda conn: tuple((r[0], r[1], tuple(r)[2:]) for r in conn.execute(sql))
            )
            return tuple(self._cached_record(nid, content, fp) for nid, content, fp in entries)
        with self._pinned_root() as root_fd:
            def read_all(conn: sqlite3.Connection) -> tuple[tuple[str, str, _Fingerprint], ...]:
                profile = _profile_identity(root_fd)
                rows = tuple(
                    (r[0], r[1], tuple(r)[2:]) for r in conn.execute(sql)
                    if not _is_excluded_note(root_fd, r[0], (r[2], r[3]), profile)
                )
                if _profile_identity(root_fd) != profile:
                    raise OSError("Profile identity changed during note listing; retry the query")
                return rows

            entries = self._store.read(read_all)
        return tuple(self._cached_record(nid, content, fp) for nid, content, fp in entries)

    def list_notes(self) -> tuple[Note, ...]:
        """Return every indexed note (call sync_from_vault first), excluding the profile file."""
        return tuple(Note(rec.id, rec.content) for rec in self.note_snapshot(check_profile=True))

    def get_profile(self) -> str | None:
        with self._pinned_root() as root_fd:
            try:
                fd = _open_regular(_PROFILE, dir_fd=root_fd)
            except FileNotFoundError:
                return None
            try:
                return _read_unchanged(fd, _fingerprint(os.fstat(fd))).decode("utf-8")
            finally:
                os.close(fd)

    def read_vault_asset(self, rel_path: str) -> bytes:
        """Read an allowlisted image file directly under ``Assets/`` inside the pinned vault root."""
        if not isinstance(rel_path, str):
            raise ValueError("Asset name must be a string")
        raw = rel_path.strip()
        if not raw or "/" in raw or "\\" in raw or "\x00" in raw or not _VAULT_ASSET_NAME_RE.fullmatch(raw):
            raise ValueError("Vault asset must be a basename-only image (png/jpg/jpeg/webp/gif)")
        with self._pinned_root() as root_fd:
            profile = _profile_identity(root_fd)
            data = _read_scoped_asset(root_fd, f"{_ASSETS_DIR}/{raw}", excluded_identity=profile)
            if _profile_identity(root_fd) != profile:
                raise OSError("Profile identity changed during asset retrieval; retry the read")
            return data

    def close(self) -> None:
        with self._lifecycle:
            if self._root_fd is not None:
                try:
                    self._store.close()
                finally:
                    os.close(self._root_fd)
                    self._root_fd = None
