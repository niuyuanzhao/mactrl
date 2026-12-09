"""Shared source and output checks for synchronous document artifact producers."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Protocol

from mpcore.cache import ArtifactCache
from mpcore.fs import resolve_within_root
from mpcore.process import ProcessResult

_MAX_PRODUCT_BYTES = 64 * 1024 * 1024


class _Runner(Protocol):
    def __call__(self, argv: list[str], *, cwd: Path, timeout: float) -> ProcessResult: ...


def _artifact_cache(root: Path | str, namespace: str) -> ArtifactCache:
    root = Path(root).resolve()
    for name in (namespace, f"{namespace}/blobs"):
        if resolve_within_root(root, name) != root / name:
            raise ValueError("Document cache directories must not be redirected.")
    return ArtifactCache(root, namespace)


def _key(*parts: str | int) -> str:
    return json.dumps(parts, separators=(",", ":"))


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LEAF_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_SourceStamp = tuple[int, int, int, int, int]


@contextmanager
def _regular_source(root: Path, relative: str) -> Iterator[BinaryIO]:
    if not isinstance(relative, str) or "\x00" in relative:
        raise ValueError("Expected a relative document path.")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Expected a relative document path without traversal.")
    directory = os.open(root.anchor, _DIRECTORY_FLAGS)
    try:
        for part in (*root.parts[1:], *parts[:-1]):
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], _LEAF_FLAGS, dir_fd=directory)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Document paths must not traverse symlinks or non-directories.") from exc
        raise
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Document source must be a regular file.")
        yield handle


def _source_stamp(source: BinaryIO) -> _SourceStamp:
    st = os.fstat(source.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _copy_source(source: BinaryIO, output: Path) -> None:
    source.seek(0)
    with output.open("xb") as target:
        shutil.copyfileobj(source, target)


def _require_unchanged(root: Path, relative: str, source: BinaryIO, original: _SourceStamp) -> None:
    with _regular_source(root, relative) as current:
        if _source_stamp(source) == _source_stamp(current) == original:
            return
    raise RuntimeError("Document source changed while preparing the artifact.")


def _check_result(result: ProcessResult, operation: str) -> None:
    if result.timed_out:
        raise TimeoutError(f"{operation} timed out.")
    if result.returncode != 0:
        raise RuntimeError(f"{operation} failed (exit status {result.returncode}).")


def _read_product(root: Path, relative: str) -> bytes:
    with _regular_source(root, relative) as handle:
        stamp = _source_stamp(handle)
        if not 0 < stamp[2] <= _MAX_PRODUCT_BYTES:
            raise ValueError("Document output must be a nonempty regular file of at most 64 MiB.")
        data = handle.read(_MAX_PRODUCT_BYTES + 1)
        if len(data) != stamp[2] or _source_stamp(handle) != stamp:
            raise ValueError("Document output changed while being read.")
        return data


def _require_pdf(data: bytes) -> bytes:
    if not data.startswith(b"%PDF-"):
        raise ValueError("Document output is not a PDF.")
    return data
