"""Content-addressed PDF figure artifacts scoped by derivative kind and variant."""

from __future__ import annotations

import hashlib
import os
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from typing import BinaryIO

from mpcore.cache import ArtifactEntry
from mpcore.process import run_argv

from ._artifacts import (
    _Runner, _artifact_cache, _check_result, _copy_source, _key, _read_product, _regular_source, _require_unchanged,
    _source_stamp,
)


_KINDS = frozenset({"furniture", "crop", "pagesvg", "figvec"})
_DIGEST_MEMO = 256


class FigureCache:
    """Share figure derivatives across byte-identical PDF copies (furniture uses its own namespace)."""

    def __init__(self, source_root: Path | str, cache_root: Path | str, *, runner: _Runner = run_argv) -> None:
        self._root = Path(os.path.realpath(source_root))
        self._cache = _artifact_cache(cache_root, "figures")
        self._furniture_cache = _artifact_cache(cache_root, "furniture")
        self._run = runner
        self._digests: OrderedDict[tuple[int, ...], str] = OrderedDict()
        self._digest_lock = threading.Lock()

    @property
    def root(self) -> Path:
        """The source root that relative ``source`` names resolve against."""
        return self._root

    def _store_for(self, kind: str):
        return self._furniture_cache if kind == "furniture" else self._cache

    @staticmethod
    def _check(kind: str, version: int, variant: str) -> None:
        if kind not in _KINDS or type(version) is not int or version < 1:
            raise ValueError("Expected a figure kind and a positive integer version.")
        if not isinstance(variant, str) or not variant.strip():
            raise ValueError("Expected a nonempty figure variant.")

    def _digest(self, handle: BinaryIO, stamp: tuple[int, ...]) -> str:
        with self._digest_lock:
            known = self._digests.get(stamp)
            if known is not None:
                self._digests.move_to_end(stamp)
                return known
        handle.seek(0)
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        with self._digest_lock:
            self._digests[stamp] = digest
            while len(self._digests) > _DIGEST_MEMO:
                self._digests.popitem(last=False)
        return digest

    def lookup(self, source: str, kind: str, version: int, variant: str) -> ArtifactEntry | None:
        """Return a cached derivative of the source's current content without building anything."""
        self._check(kind, version, variant)
        with _regular_source(self._root, source) as handle:
            stamp = _source_stamp(handle)
            digest = self._digest(handle, stamp)
            _require_unchanged(self._root, source, handle, stamp)
        return self._store_for(kind).lookup(_key(kind, version, digest, variant))

    def stage_copy(self, source: str, destination: Path) -> str:
        """Copy the verified regular source to a private path; returns its sha256 content digest."""
        with _regular_source(self._root, source) as handle:
            stamp = _source_stamp(handle)
            digest = self._digest(handle, stamp)
            _copy_source(handle, destination)
            _require_unchanged(self._root, source, handle, stamp)
        return digest

    def publish_digest(self, digest: str, kind: str, version: int, variant: str, data: bytes) -> ArtifactEntry:
        """Publish a derivative computed from a staged copy whose digest came from stage_copy."""
        self._check(kind, version, variant)
        if not isinstance(data, bytes) or not data:
            raise ValueError("Figure derivatives must be nonempty bytes.")
        return self._store_for(kind).publish(
            _key(kind, version, digest, variant), data, meta={"kind": kind, "sha256": digest},
        )

    def get_or_build(
        self,
        source: str,
        kind: str,
        *,
        version: int,
        variant: str,
        producer: Callable[[Path], bytes],
    ) -> ArtifactEntry:
        """Cache a derivative of the resolved PDF; only the producer runs on a miss."""
        self._check(kind, version, variant)
        with _regular_source(self._root, source) as handle:
            stamp = _source_stamp(handle)
            digest = self._digest(handle, stamp)
            _require_unchanged(self._root, source, handle, stamp)
            key = _key(kind, version, digest, variant)

            def build() -> bytes:
                with TemporaryDirectory(prefix="mpfigures-") as scratch:
                    path = Path(scratch).resolve() / "input.pdf"
                    _copy_source(handle, path)
                    _require_unchanged(self._root, source, handle, stamp)
                    data = producer(path)
                    if not isinstance(data, bytes) or not data:
                        raise ValueError("Figure producer must return nonempty bytes.")
                    _require_unchanged(self._root, source, handle, stamp)
                    return data

            entry = self._store_for(kind).publish(key, build, meta={"kind": kind, "sha256": digest})
            _require_unchanged(self._root, source, handle, stamp)
            return entry

    def crop(
        self, source: str, *, page: int, box: tuple[int, int, int, int], dpi: int = 144
    ) -> ArtifactEntry:
        """Render a one-based PDF page crop to PNG in Poppler pixel coordinates."""
        if (type(page) is not int or page < 1 or type(dpi) is not int or not 1 <= dpi <= 600
                or len(box) != 4 or any(type(value) is not int or value < 0 for value in box)
                or not 1 <= box[2] <= 8192 or not 1 <= box[3] <= 8192):
            raise ValueError("Invalid page, DPI, or pixel crop box.")
        x, y, width, height = map(str, box)

        def produce(path: Path) -> bytes:
            with TemporaryDirectory(prefix="mpfigures-") as scratch:
                directory = Path(scratch).resolve()
                argv = ["pdftocairo", "-png", "-singlefile", "-f", str(page), "-l", str(page), "-r", str(dpi),
                        "-x", x, "-y", y, "-W", width, "-H", height, str(path), str(directory / "crop")]
                _check_result(self._run(argv, cwd=directory, timeout=30), "PDF crop")
                data = _read_product(directory, "crop.png")
                if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("Figure output is not a PNG.")
                return data

        return self.get_or_build(source, "crop", version=1, variant=_key("poppler", page, dpi, *box), producer=produce)
