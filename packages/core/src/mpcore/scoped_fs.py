"""Descriptor-relative root containment and FTS literal helpers shared across stores."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import suppress
from pathlib import Path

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
