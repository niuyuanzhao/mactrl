"""Descriptor-relative root containment and FTS literal helpers shared across stores."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from mpcore.fs import DigestMismatchError, _fsync_dir_fd, _write_all_fd, file_lock, sha256_hex

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_REGULAR = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def relative_parts(rel_path: str) -> tuple[str, ...]:
    """Split a nonempty relative path while rejecting absolute paths, NULs, and parent traversal."""
    path = Path(rel_path)
    if path.is_absolute() or not path.parts or ".." in path.parts or "\0" in rel_path:
        raise ValueError("Expected a nonempty relative path without parent traversal")
    return path.parts


def open_scoped_directory(parts: tuple[str, ...], *, dir_fd: int, create: bool = False) -> int:
    """Walk directory components from a pinned dir_fd using O_DIRECTORY|O_NOFOLLOW."""
    fd = os.dup(dir_fd)
    try:
        for part in parts:
            try:
                child = os.open(part, _DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_scoped_root(path: Path | str) -> int:
    """Pin an existing trusted root directory FD while rejecting symlink ancestors."""
    absolute = Path(path).absolute()
    if ".." in absolute.parts:
        raise ValueError("Root path must not contain parent traversal")
    anchor = os.open(absolute.anchor, _DIRECTORY)
    try:
        return open_scoped_directory(absolute.parts[1:], dir_fd=anchor)
    finally:
        os.close(anchor)


def open_scoped_regular(path: Path | str, *, dir_fd: int | None = None) -> int:
    """Open a regular file with O_NOFOLLOW|O_NONBLOCK and verify S_ISREG on the opened FD."""
    fd = os.open(path, _REGULAR, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_component(name: str) -> None:
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise ValueError("Expected a single relative path component")


@contextmanager
def open_beneath_root(root: Path, rel_parts: Sequence[str], *, follow_final: bool = False) -> Iterator[int]:
    """Yield a pinned regular file FD; optionally resolve a final relative alias within its parent."""
    parts = tuple(rel_parts)
    if not parts or isinstance(rel_parts, str):
        raise ValueError("Expected nonempty relative path components")
    for part in parts:
        _check_component(part)
    root_fd = open_scoped_root(root)
    try:
        parent = open_scoped_directory(parts[:-1], dir_fd=root_fd)
        try:
            leaf = parts[-1]
            try:
                fd = open_scoped_regular(leaf, dir_fd=parent)
            except OSError as exc:
                if not follow_final or exc.errno != errno.ELOOP:
                    raise
                target = os.readlink(leaf, dir_fd=parent).split("/")
                for part in target:
                    _check_component(part)
                alias_parent = open_scoped_directory(tuple(target[:-1]), dir_fd=parent)
                try:
                    fd = open_scoped_regular(target[-1], dir_fd=alias_parent)
                finally:
                    os.close(alias_parent)
            try:
                yield fd
            finally:
                os.close(fd)
        finally:
            os.close(parent)
    finally:
        os.close(root_fd)


def _pinned_digest(dir_fd: int, name: str) -> tuple[str | None, tuple[int, int, int, int, int] | None]:
    try:
        fd = open_scoped_regular(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, None
    try:
        before = file_snapshot(os.fstat(fd))
        remaining = before[2]
        digest = hashlib.sha256()
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                raise DigestMismatchError("Target shrank during verification.")
            digest.update(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1) or before != file_snapshot(os.fstat(fd)):
            raise DigestMismatchError("Target changed during verification.")
        return digest.hexdigest(), before
    finally:
        os.close(fd)


def stage_and_publish_pinned(
    dir_fd: int,
    name: str,
    data: bytes,
    *,
    file_mode: int = 0o600,
    expected_digest: str | None = None,
    expect_absent: bool = False,
    fsync_dir: bool = True,
) -> str:
    """Publish via a pinned directory under a companion lock; return the digest of committed bytes.

    Digest CAS is serialized with other writers using the same companion lock. Exclusive
    publication also atomically refuses any existing destination, even a noncooperating writer.
    """
    _check_component(name)
    if expect_absent and expected_digest is not None:
        raise ValueError("expected_digest and expect_absent are mutually exclusive")
    digest = sha256_hex(data)
    with file_lock(f".{name}.lock", dir_fd=dir_fd):
        temporary = f".stage-{uuid.uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            _write_all_fd(fd, data, error_message="Short write during pinned publication.")
            os.fchmod(fd, file_mode)
            os.fsync(fd)
            identity = None
            if expected_digest is not None:
                actual, identity = _pinned_digest(dir_fd, name)
                if actual != expected_digest:
                    raise DigestMismatchError(
                        "On-disk digest does not match expected precondition.",
                        expected_digest=expected_digest, actual_digest=actual,
                    )
            if expect_absent:
                os.link(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            else:
                try:
                    existing = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if identity is not None and (existing is None or file_snapshot(existing) != identity):
                    raise DigestMismatchError("Target changed before publication.")
                if existing is not None and not stat.S_ISREG(existing.st_mode):
                    raise ValueError("Publication target must be a regular file.")
                os.replace(temporary, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            os.close(fd)
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=dir_fd)
        if fsync_dir:
            _fsync_dir_fd(dir_fd)
    return digest


def read_scoped_asset(
    root_fd: int,
    rel_path: str,
    *,
    excluded_identity: tuple[int, int] | None = None,
) -> bytes:
    """Read a regular file beneath a pinned root FD without following symlinks or blocking on FIFOs."""
    *parents, leaf = relative_parts(rel_path)
    try:
        parent = open_scoped_directory(tuple(parents), dir_fd=root_fd)
        try:
            fd = open_scoped_regular(leaf, dir_fd=parent)
        finally:
            os.close(parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
            raise ValueError("Asset path must contain only real directories and a regular file") from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        if excluded_identity is not None:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == excluded_identity:
                raise ValueError("Asset is excluded")
        return handle.read()


def file_snapshot(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Project an os.stat_result into a 5-tuple (dev, ino, size, mtime_ns, ctime_ns) identity."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def fts_literal(query: str) -> str | None:
    """Encode a plain-text SQLite FTS5 literal, rejecting blank, NUL, or non-UTF-8 inputs."""
    if not query.strip() or "\0" in query:
        return None
    try:
        query.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return '"' + query.replace('"', '""') + '"'
