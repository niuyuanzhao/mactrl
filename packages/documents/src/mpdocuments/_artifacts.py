"""Shared source and output checks for synchronous document artifact producers."""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, Protocol

from mpcore.cache import ArtifactCache, ArtifactEntry
from mpcore.fs import resolve_within_root
from mpcore.process import ProcessResult
from mpcore.scoped_fs import file_snapshot, open_beneath_root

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


_SourceStamp = tuple[int, int, int, int, int]


@contextmanager
def _regular_source(root: Path, relative: str) -> Iterator[BinaryIO]:
    if not isinstance(relative, str) or "\x00" in relative:
        raise ValueError("Expected a relative document path.")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Expected a relative document path without traversal.")
    try:
        with open_beneath_root(root, parts) as fd:
            with os.fdopen(os.dup(fd), "rb") as handle:
                yield handle
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("Document paths must not traverse symlinks or non-directories.") from exc
        raise


def _source_stamp(source: BinaryIO) -> _SourceStamp:
    return file_snapshot(os.fstat(source.fileno()))


def _copy_source(source: BinaryIO, output: Path) -> None:
    source.seek(0)
    with output.open("xb") as target:
        shutil.copyfileobj(source, target)


def _require_unchanged(root: Path, relative: str, source: BinaryIO, original: _SourceStamp) -> None:
    with _regular_source(root, relative) as current:
        if _source_stamp(source) == _source_stamp(current) == original:
            return
    raise RuntimeError("Document source changed while preparing the artifact.")


def _stage_and_publish(
    cache: ArtifactCache,
    root: Path,
    relative: str,
    handle: BinaryIO,
    stamp: _SourceStamp,
    *,
    key: str,
    meta: dict[str, Any],
    scratch_prefix: str,
    input_name: str,
    produce: Callable[[Path, str], bytes],
) -> ArtifactEntry:
    """Stage an unchanged copy into a scratch dir, invoke producer, recheck source, and publish."""
    def build() -> bytes:
        with TemporaryDirectory(prefix=scratch_prefix) as scratch:
            directory = Path(scratch).resolve()
            _copy_source(handle, directory / input_name)
            _require_unchanged(root, relative, handle, stamp)
            data = produce(directory, input_name)
            _require_unchanged(root, relative, handle, stamp)
            return data

    entry = cache.publish(key, build, meta=meta)
    _require_unchanged(root, relative, handle, stamp)
    return entry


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
