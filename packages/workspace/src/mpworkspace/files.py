"""Contained file access, streamed uploads, delivery plans, and metadata-only preview observations."""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import errno
import mimetypes
import os
import re
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from time import monotonic
from typing import Any, Literal, TypedDict
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict

from mpcore import fs
from mpcore.cache import ObservedSource, WorkPool
from mpcore.scoped_fs import open_scoped_directory, open_scoped_root
from mpworkspace.config import WorkspaceConfig
from mpworkspace.tmux_ops import unsafe_tmux_project
from mpworkspace.ui_text import ui_text

_FileStatus = Literal["ok", "dataless", "missing", "unknown"]
DEFAULT_DIRECTORY_SORT = "mtime"
_SORT_KEYS = ("name", "mtime", "size")
UPLOAD_MAX_BYTES = 2 * 1024**3
UPLOAD_FREE_MARGIN_BYTES = 2 * 1024**3
DOWNLOAD_CHUNK_BYTES = 512 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".json", ".yaml", ".yml", ".sh", ".zsh", ".bash", ".c", ".h",
    ".cpp", ".rs", ".go", ".java", ".rb", ".toml", ".ini", ".cfg", ".conf", ".css", ".html", ".xml", ".sql", ".tex",
    ".log", ".csv", ".gitignore", ".env", ".lock",
})
IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".svg": "image/svg+xml",
    ".webp": "image/webp", ".bmp": "image/bmp", ".ico": "image/x-icon", ".avif": "image/avif",
}
OFFICE_EXTENSIONS = frozenset({".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp"})
_SVG_CSP = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
_RENAME_EXCL = 0x00000004
_RENAMEX_FALLBACK_ERRNOS = frozenset(
    e for e in (getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None), errno.EINVAL,
                getattr(errno, "ENOSYS", None)) if e is not None
)
_SAME_PAGE_SITES = (None, "same-origin", "none")
# Capture process umask once at import time (single-threaded); os.umask() is process-global and
# unsafe to toggle from worker threads while other threads create 0600 secret files.
_UPLOAD_UMASK = os.umask(0o022)
os.umask(_UPLOAD_UMASK)


class _FileState(TypedDict):
    status: _FileStatus
    ver: str | None
    meta: str | None


class _StatBatch(TypedDict):
    at: int
    states: dict[str, _FileState]


class _ListEntry(TypedDict):
    name: str
    dir: bool
    size: int
    mtime: int
    mtime_ns: int
    cloud: bool


class FileMeta(BaseModel):
    """Metadata-only file identity and version summary."""

    model_config = ConfigDict(frozen=True)

    rel: str
    status: _FileStatus
    size: int | None
    mtime_ns: int | None
    ver: str | None
    meta: str | None
    content_type: str | None


def _guess_content_type(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _format_ver(mtime_ns: int | None, size: int | None) -> str | None:
    if mtime_ns is None or size is None:
        return None
    return f"{mtime_ns}-{size}"


def _format_meta(
    dev: int | None,
    ino: int | None,
    mtime_ns: int | None,
    ctime_ns: int | None,
    size: int | None,
) -> str | None:
    if dev is None or ino is None or mtime_ns is None or ctime_ns is None or size is None:
        return None
    return f"{dev}-{ino}-{mtime_ns}-{ctime_ns}-{size}"


def _format_stat_meta(snapshot: os.stat_result) -> str | None:
    return _format_meta(
        getattr(snapshot, "st_dev", None),
        getattr(snapshot, "st_ino", None),
        getattr(snapshot, "st_mtime_ns", None),
        getattr(snapshot, "st_ctime_ns", None),
        getattr(snapshot, "st_size", None),
    )


def _empty_meta(rel: str, status: _FileStatus) -> tuple[FileMeta, bool]:
    return (
        FileMeta(
            rel=rel,
            status=status,
            size=None,
            mtime_ns=None,
            ver=None,
            meta=None,
            content_type=None,
        ),
        False,
    )


def _inspect(path: Path, rel: str = "") -> tuple[FileMeta, bool]:
    """Project a single passive lstat observation into FileMeta without opening or hydrating."""
    probe = fs.stat_passive(path)
    if probe.status == "missing":
        return _empty_meta(rel, "missing")
    if probe.status == "unknown":
        if probe.error and ("Not a directory" in probe.error or "No such file" in probe.error):
            return _empty_meta(rel, "missing")
        return _empty_meta(rel, "unknown")
    if probe.status not in ("ok", "dataless"):
        return _empty_meta(rel, "unknown")

    is_dir = bool(probe.is_dir)
    mode = probe.mode
    if mode is not None:
        if stat.S_ISLNK(mode):
            return _empty_meta(rel, "unknown")
        is_dir = stat.S_ISDIR(mode)
        if not is_dir and not stat.S_ISREG(mode):
            return _empty_meta(rel, "unknown")
    elif probe.status == "ok":
        return _empty_meta(rel, "unknown")

    ver = _format_ver(probe.mtime_ns, probe.size)
    meta_token = _format_meta(probe.dev, probe.ino, probe.mtime_ns, probe.ctime_ns, probe.size)
    content_type = None if is_dir else _guess_content_type(path.name)
    return (
        FileMeta(
            rel=rel,
            status=probe.status,
            size=probe.size,
            mtime_ns=probe.mtime_ns,
            ver=ver,
            meta=meta_token,
            content_type=content_type,
        ),
        is_dir,
    )


def _preview_state(path: str) -> _FileState:
    info, is_dir = _inspect(Path(path))
    if is_dir or info.status not in ("ok", "dataless"):
        status: _FileStatus = "unknown" if is_dir else info.status
        return {"status": status, "ver": None, "meta": None}
    return {"status": info.status, "ver": info.ver, "meta": info.meta}



def parse_byte_range(header: str | None, size: int) -> tuple[int, int] | Literal["invalid"] | None:
    """Parse a single ``bytes=`` range into inclusive (start, end); None ignores the header."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    spec = header[6:].strip()
    if "-" not in spec:
        return "invalid"
    first, _, last = spec.partition("-")
    try:
        if first == "":
            count = int(last)
            if count <= 0 or size <= 0:
                return "invalid"
            start, end = max(0, size - count), size - 1
        else:
            start = int(first)
            end = int(last) if last != "" else size - 1
    except ValueError:
        return "invalid"
    if start < 0 or end < start or start >= size:
        return "invalid"
    return start, min(end, size - 1)


def attachment_header(name: str) -> str:
    """Content-Disposition with an ASCII fallback name and the RFC 5987 UTF-8 ``filename*``."""
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", name) or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def safe_upload_name(name: str) -> str | None:
    """Reduce a client file name to a plain basename; None when nothing safe remains."""
    if not isinstance(name, str):
        return None
    clean = name.replace("\\", "/").split("/")[-1].strip()
    clean = "".join(ch for ch in clean if ord(ch) >= 32 and ch != "\x7f")
    if not clean or clean in (".", "..") or len(clean.encode("utf-8")) > 255:
        return None
    return clean


def free_upload_name(directory: Path, name: str) -> str | None:
    """Return name, or ``stem (N)ext`` for the first N in 2..999 that does not exist yet."""
    if not os.path.lexists(directory / name):
        return name
    stem, ext = os.path.splitext(name)
    for index in range(2, 1000):
        candidate = f"{stem} ({index}){ext}"
        if not os.path.lexists(directory / candidate):
            return candidate
    return None


_RENAMEX_LOCK = threading.Lock()
_RENAMEX: list[Any] = []


def _renamex_function() -> Any:
    with _RENAMEX_LOCK:
        if not _RENAMEX:
            try:
                libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
                function = libc.renamex_np
                function.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
                function.restype = ctypes.c_int
            except (OSError, AttributeError):
                function = None
            _RENAMEX.append(function)
        return _RENAMEX[0]


def rename_no_replace(source: Path, destination: Path) -> None:
    """Atomically rename without replacing an existing destination (raises FileExistsError)."""
    function = _renamex_function()
    if function is not None:
        if function(os.fsencode(source), os.fsencode(destination), _RENAME_EXCL) == 0:
            return
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), str(destination))
        if code not in _RENAMEX_FALLBACK_ERRNOS:
            raise OSError(code, os.strerror(code), str(destination))
    os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        os.replace(source, destination)
    except OSError:
        destination.unlink(missing_ok=True)
        raise


class UploadSession:
    """One streamed upload: a private ``.<name>.part-*`` temp file published without overwrite.

    Lifecycle is single-owner: once ``publish`` claims the session, ``abort`` can never unlink
    the published destination (and an already-aborted session refuses ``write``/``publish``).
    """

    def __init__(self, root: Path, directory: Path, name: str) -> None:
        self._root = root
        self._directory = directory
        self._name = name
        stem = name.encode("utf-8")[:100].decode("utf-8", "ignore")
        try:
            fd, temp_name = tempfile.mkstemp(prefix=f".{stem}.part-", dir=directory)
        except OSError:
            raise ValueError("open") from None
        self._temp: Path | None = Path(temp_name)
        self._handle = os.fdopen(fd, "wb")
        self._lock = threading.Lock()
        self._state: Literal["open", "publishing", "published", "aborted"] = "open"
        self.bytes_received = 0
        self.published = False

    def write(self, chunk: bytes) -> None:
        """Append a body chunk; ValueError('too_big' | 'write') aborts the upload."""
        with self._lock:
            if self._state != "open" or self._handle is None:
                raise ValueError("write")
            self.bytes_received += len(chunk)
            if self.bytes_received > UPLOAD_MAX_BYTES:
                raise ValueError("too_big")
            try:
                self._handle.write(chunk)
            except OSError:
                raise ValueError("write") from None

    def abort(self) -> None:
        """Close and delete this request's own temp file if not already publishing/published (idempotent)."""
        with self._lock:
            if self._state != "open":
                return
            self._state = "aborted"
            handle, self._handle = self._handle, None
            temp, self._temp = self._temp, None
        self._cleanup_files(handle, temp)

    @staticmethod
    def _cleanup_files(handle: Any, temp: Path | None) -> None:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        if temp is not None:
            temp.unlink(missing_ok=True)

    def publish(self) -> dict[str, Any]:
        """Publish under the first free name; return the legacy receipt plus the absolute path."""
        with self._lock:
            if self._state != "open" or self._handle is None or self._temp is None:
                raise ValueError("write")
            self._state = "publishing"
            handle, self._handle = self._handle, None
            temp, self._temp = self._temp, None
        try:
            handle.close()
            os.chmod(temp, 0o666 & ~_UPLOAD_UMASK)
            real_dir = os.path.realpath(self._directory)
            for _ in range(16):
                candidate = free_upload_name(self._directory, self._name)
                if candidate is None:
                    break
                destination = self._directory / candidate
                if os.path.dirname(os.path.realpath(destination)) != real_dir:
                    raise ValueError("name")
                try:
                    rename_no_replace(temp, destination)
                except FileExistsError:
                    continue
                with self._lock:
                    self._state = "published"
                self.published = True
                return {
                    "ok": True,
                    "name": candidate,
                    "rel": os.path.relpath(destination, self._root),
                    "bytes": self.bytes_received,
                    "renamed": candidate != self._name,
                    "path": str(destination),
                }
            raise FileExistsError(errno.EEXIST, "No free upload name.", str(self._directory / self._name))
        except BaseException:
            with self._lock:
                self._state = "aborted"
            self._cleanup_files(None, temp)
            raise


class FileService:
    """Contained workspace file operations and passive preview stat cache."""

    def __init__(
        self,
        config: WorkspaceConfig,
        *,
        allow_abs: bool = False,
        materializer: Callable[[Path], None] | None = None,
        preview_converters: Mapping[str, Callable[[Path], tuple[bytes | Path, str]]] | None = None,
    ) -> None:
        if not mimetypes.inited:
            mimetypes.init()  # load the system type map at construction, never inside a passive probe
        self._root = config.docs_root.absolute()
        self._lock_dir = config.state_dir / "locks"
        self._allow_abs = allow_abs
        self._materializer = materializer
        self._converters = dict(preview_converters or {})
        self._stat_pool = WorkPool()
        self._stat_ttl = config.stat_ttl_seconds
        self._stats = ObservedSource(self._observe, ttl_seconds=self._stat_ttl, clock=monotonic)
        self._stat_bypass_until: OrderedDict[str, float] = OrderedDict()

    def close(self) -> None:
        """Close the stat worker pool; call off the event loop when draining work."""
        self._stat_pool.shutdown()

    def invalidate_stat(self, path: Path | str) -> None:
        """Invalidate a cached stat observation on the serving event loop."""
        self._stats.invalidate(os.fspath(path))

    def bypass_stat_cache(self, path: Path | str) -> None:
        """Drop an authorized, resolved path's stat and bypass caching for one TTL on the serving loop."""
        key = os.fspath(path)
        self.invalidate_stat(key)  # Fence off probes that started before the fresh read.
        if self._stat_ttl:
            now = monotonic()
            deadlines = self._stat_bypass_until
            while deadlines and next(iter(deadlines.values())) <= now:
                deadlines.popitem(last=False)
            deadlines[key] = now + self._stat_ttl
            deadlines.move_to_end(key)

    def _resolve(self, rel_path: str, absolute: bool = False, *, allow_root: bool = False,
                 allow_abs: bool = False) -> Path:
        if not isinstance(rel_path, str):
            raise ValueError("Path must be a string.")
        if absolute or rel_path.startswith("abs:"):
            raw = rel_path.removeprefix("abs:")
            if not (self._allow_abs or allow_abs) or not raw.startswith("/"):
                raise ValueError("Absolute file access is not allowed for this path.")
            return fs.resolve_within_root("/", raw.lstrip("/"))
        return fs.resolve_within_root(self._root, rel_path, allow_root_alias=allow_root)

    def list_dir(self, rel_path: str = "", *, sort: str = DEFAULT_DIRECTORY_SORT) -> list[_ListEntry]:
        """List visible regular files and subdirectories without opening file contents."""
        if sort not in _SORT_KEYS:
            raise ValueError(f"Unsupported sort key: {sort!r}")
        target = self._resolve(rel_path, allow_root=True)
        entries: list[_ListEntry] = []
        with os.scandir(target) as children:
            for child in children:
                if child.name.startswith("."):
                    continue
                child_rel = f"{rel_path.rstrip('/')}/{child.name}" if rel_path else child.name
                info, is_dir = _inspect(Path(child.path), rel=child_rel)
                if info.status not in ("ok", "dataless") or info.mtime_ns is None or info.size is None:
                    continue
                entries.append(
                    {
                        "name": child.name,
                        "dir": is_dir,
                        "size": 0 if is_dir else info.size,
                        "mtime": info.mtime_ns // 1_000_000_000,
                        "mtime_ns": info.mtime_ns,
                        "cloud": info.status == "dataless",
                    }
                )
        if sort == "mtime":
            return sorted(entries, key=lambda entry: (not entry["dir"], -entry["mtime_ns"], entry["name"].casefold()))
        if sort == "size":
            return sorted(entries, key=lambda entry: (not entry["dir"], -entry["size"], entry["name"].casefold()))
        return sorted(entries, key=lambda entry: (not entry["dir"], entry["name"].casefold(), entry["name"]))

    def _root_real(self) -> str:
        return os.path.realpath(self._root)

    def _contained_real(self, rel: str) -> Path | None:
        """Resolve a relative path through symlinks to a real path inside the docs root, else None."""
        if not isinstance(rel, str) or "\x00" in rel:
            return None
        root = self._root_real()
        target = os.path.realpath(os.path.join(root, rel.lstrip("/")))
        if target != root and not target.startswith(root + os.sep):
            return None
        return Path(target)

    def list_legacy(self, rel: str, sort: str = DEFAULT_DIRECTORY_SORT) -> dict[str, Any]:
        """List one folder in the legacy shape; ValueError when the path is not a contained folder."""
        target = self._contained_real(rel)
        if target is None or not target.is_dir():
            raise ValueError("forbidden")
        entries: list[dict[str, Any]] = []
        with os.scandir(target) as children:
            for child in children:
                if child.name.startswith("."):
                    continue
                try:
                    is_dir = child.is_dir()
                    info = child.stat()
                except OSError:
                    continue
                entry: dict[str, Any] = {"name": child.name, "dir": is_dir, "size": 0 if is_dir else info.st_size,
                                         "mtime": int(info.st_mtime)}
                if not is_dir and getattr(info, "st_flags", 0) & fs.SF_DATALESS:
                    entry["cloud"] = True
                entries.append(entry)
        if sort == "mtime":
            entries.sort(key=lambda item: (not item["dir"], -item["mtime"]))
        elif sort == "size":
            entries.sort(key=lambda item: (not item["dir"], -item["size"]))
        else:
            entries.sort(key=lambda item: (not item["dir"], item["name"].lower()))
        relative = os.path.relpath(target, self._root_real())
        return {"path": "" if relative == "." else relative, "entries": entries}

    def resolve_delivery_target(self, rel: str, raw_abs: str = "", fetch_site: str | None = None) -> Path | None:
        """Resolve /api/file input to a real regular file; absolute paths only for same-page requests."""
        if raw_abs:
            if fetch_site not in _SAME_PAGE_SITES or not os.path.isabs(raw_abs) or "\x00" in raw_abs:
                return None
            target = Path(os.path.realpath(raw_abs))
        else:
            target = self._contained_real(rel)
        if target is None:
            return None
        try:
            info = target.lstat()
        except OSError:
            return None
        return target if stat.S_ISREG(info.st_mode) else None

    def stat_token(self, rel: str, raw_abs: str = "", fetch_site: str | None = None) -> dict[str, str]:
        """Return {ver, meta} version tokens for a file without reading it ("" when unavailable)."""
        target = self.resolve_delivery_target(rel, raw_abs, fetch_site)
        if target is None:
            return {"ver": "", "meta": ""}
        info, _ = _inspect(target)
        return {"ver": info.ver or "", "meta": info.meta or ""}

    def materialize_if_dataless(self, target: Path) -> str | None:
        """Materialize an iCloud placeholder through the injected materializer; return a failure message."""
        if fs.stat_passive(target).status != "dataless":
            return None
        if self._materializer is None:
            return ui_text("files.icloud_no_materializer")
        try:
            self._materializer(target)
        except (OSError, RuntimeError, ValueError) as exc:
            text = str(exc)
            prefix = ui_text("files.icloud_failed", reason="").rstrip("\n")
            if prefix and text.startswith(prefix):
                return text if text.endswith("\n") else text + "\n"
            return ui_text("files.icloud_failed", reason=text)
        if fs.stat_passive(target).status == "dataless":
            return ui_text("files.icloud_still_placeholder")
        return None

    def delivery_plan(self, target: Path, download: bool, as_kind: str = "") -> dict[str, Any]:
        """Decide headers and either an inline body or a (path, size, ver) binary stream for /api/file."""
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("not a regular file")
        ver = f"{info.st_mtime_ns}-{info.st_size}"
        meta = f"{info.st_dev}-{info.st_ino}-{info.st_mtime_ns}-{info.st_ctime_ns}-{info.st_size}"
        ext = target.suffix.lower()
        binary = {"path": str(target), "size": info.st_size, "ver": ver}
        if not download:
            if as_kind == "pdf" and ext in OFFICE_EXTENSIONS:
                converter = self._converters.get("office-pdf")
                if converter is None:
                    return {"status": 415, "headers": {"Content-Type": "application/json; charset=UTF-8"},
                            "body": b'{"error": "no_converter"}'}
            else:
                converter = self._converters.get(ext)
            if converter is not None:
                try:
                    converted, content_type = converter(target)
                except Exception as exc:
                    status, reason = getattr(exc, "status", None), getattr(exc, "reason", None)
                    if not isinstance(status, int) or not isinstance(reason, str):
                        raise
                    # Converter refusals (Office 502, EPUB 415, ...) carry a user-facing reason.
                    return {"status": status, "headers": {"Content-Type": "text/plain; charset=utf-8"},
                            "body": reason.encode("utf-8")}
                headers = {"Content-Type": content_type, "X-Doc-Ver": ver, "X-Doc-Meta": meta}
                if isinstance(converted, Path):
                    out_info = converted.stat()
                    if content_type == "application/pdf":
                        headers["Content-Disposition"] = "inline"
                    return {"path": str(converted), "size": out_info.st_size, "ver": ver, "headers": headers}
                return {"headers": headers, "body": converted}
            if ext == ".pdf":
                return {**binary, "headers": {"Content-Type": "application/pdf", "Content-Disposition": "inline",
                                              "X-Doc-Ver": ver, "X-Doc-Meta": meta}}
            if ext in IMAGE_TYPES:
                headers = {"Content-Type": IMAGE_TYPES[ext], "X-Doc-Ver": ver, "X-Doc-Meta": meta}
                if ext == ".svg":
                    headers["Content-Security-Policy"] = _SVG_CSP
                return {**binary, "headers": headers}
            if (ext in TEXT_EXTENSIONS or ext == "") and info.st_size <= MAX_TEXT_BYTES:
                fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                try:
                    snapshot = os.fstat(fd)
                    if not stat.S_ISREG(snapshot.st_mode):
                        raise PermissionError("not a regular file")
                    handle = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                with handle:
                    raw = handle.read(MAX_TEXT_BYTES + 1)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None:
                    # Universal newlines, as the legacy text read did: CRLF and CR become LF.
                    raw = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
                    fd_ver = f"{snapshot.st_mtime_ns}-{snapshot.st_size}"
                    fd_meta = (f"{snapshot.st_dev}-{snapshot.st_ino}-{snapshot.st_mtime_ns}-"
                               f"{snapshot.st_ctime_ns}-{snapshot.st_size}")
                    return {"headers": {"Content-Type": "text/plain; charset=utf-8", "X-Doc-Ver": fd_ver,
                                        "X-Doc-Meta": fd_meta, "Cache-Control": "no-store"}, "body": raw}
        return {**binary, "headers": {"Content-Type": "application/octet-stream",
                                      "Content-Disposition": attachment_header(target.name)}}

    def begin_upload(self, directory_rel: str, name: str, declared_length: int = 0) -> UploadSession:
        """Validate an upload target and open its private temp file; ValueError carries the legacy code."""
        directory = self._contained_real(directory_rel)
        if directory is None or not directory.is_dir():
            raise ValueError("path")
        clean = safe_upload_name(name)
        if not clean:
            raise ValueError("name")
        if declared_length > UPLOAD_MAX_BYTES:
            raise ValueError("too_big")
        try:
            vfs = os.statvfs(directory)
            if vfs.f_bavail * vfs.f_frsize < declared_length + UPLOAD_FREE_MARGIN_BYTES:
                raise ValueError("no_space")
        except OSError:
            pass
        return UploadSession(Path(self._root_real()), directory, clean)

    def create_folder(self, rel: Any, name: Any) -> tuple[int, dict[str, Any]]:
        """Create one folder beneath the docs root with an O_NOFOLLOW directory walk."""
        if (not isinstance(name, str) or not name.strip() or name in (".", "..") or "/" in name
                or unsafe_tmux_project(name)):
            return 400, {"ok": False, "why": "bad_name"}
        try:
            if len(name.encode("utf-8")) > 255:
                return 400, {"ok": False, "why": "bad_name"}
        except UnicodeError:
            return 400, {"ok": False, "why": "bad_name"}
        if not isinstance(rel, str) or os.path.isabs(rel) or "\x00" in rel or ".." in rel.split(os.sep):
            return 400, {"ok": False, "why": "bad_parent"}
        parent = self._contained_real(rel)
        if parent is None:
            return 403, {"ok": False, "why": "outside_root"}
        root = self._root_real()
        relative = os.path.relpath(parent, root)
        parts = () if relative == "." else tuple(relative.split(os.sep))
        try:
            root_fd = open_scoped_root(root)
            try:
                dir_fd = open_scoped_directory(parts, dir_fd=root_fd)
                try:
                    os.mkdir(name, dir_fd=dir_fd)
                finally:
                    os.close(dir_fd)
            finally:
                os.close(root_fd)
        except FileExistsError:
            return 409, {"ok": False, "why": "exists"}
        except PermissionError:
            return 403, {"ok": False, "why": "permission"}
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ESTALE):
                return 400, {"ok": False, "why": "bad_parent"}
            if exc.errno == errno.ENAMETOOLONG:
                return 400, {"ok": False, "why": "name_too_long"}
            return 500, {"ok": False, "why": "mkdir_failed"}
        return 201, {"ok": True, "rel": os.path.relpath(os.path.join(parent, name), root)}

    async def _observe(self, key: str) -> _FileState:
        return await self._stat_pool.submit(_preview_state, key, timeout=15)

    async def _stat_state(self, key: str) -> _FileState:
        bypass_until = self._stat_bypass_until.get(key)
        if bypass_until is not None:
            if monotonic() < bypass_until:
                return await self._observe(key)
            del self._stat_bypass_until[key]
        return (await self._stats.get(key)).value

    def _resolve_stat_paths(self, items: list[tuple[str, bool]], allow_abs: bool = False) -> list[Path | None]:
        paths: list[Path | None] = []
        for rel_path, absolute in items:
            try:
                paths.append(self._resolve(rel_path, absolute, allow_abs=allow_abs))
            except (ValueError, OSError):
                paths.append(None)
        return paths

    async def stat_batch(self, items: Sequence[Mapping[str, Any]], *, allow_abs: bool = False) -> _StatBatch:
        """Probe metadata for 1 to 64 preview items without opening files or touching DB state.

        Absolute items (``abs: true`` or ``abs:/path``) are resolved only when ``allow_abs`` (same-page
        request) or the service-wide ``allow_abs`` is set; otherwise they report ``unknown``.
        """
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes, bytearray)):
            raise ValueError("Stat requires a sequence of 1 to 64 items.")
        if not 1 <= len(items) <= 64:
            raise ValueError("Stat requires 1 to 64 items.")
        ids: list[str] = []
        requests: list[tuple[str, bool]] = []
        for item in items:
            if not isinstance(item, Mapping):
                raise ValueError("Each stat item must be a mapping.")
            item_id = item.get("id")
            rel_path = item.get("rel", item.get("path"))
            absolute = item.get("abs", False)
            if not isinstance(item_id, str) or not item_id or not isinstance(rel_path, str) or not rel_path:
                raise ValueError("Each stat item requires a non-empty id and rel/path.")
            if not isinstance(absolute, bool):
                raise ValueError("Stat abs must be a boolean.")
            ids.append(item_id)
            requests.append((rel_path, absolute))

        paths = await self._stat_pool.submit(self._resolve_stat_paths, requests, allow_abs, timeout=15)
        probes = dict.fromkeys(str(path) for path in paths if path is not None)
        results = await asyncio.gather(*(self._stat_state(key) for key in probes))
        by_path = dict(zip(probes, results, strict=True))
        states: dict[str, _FileState] = {}
        for item_id, path in zip(ids, paths, strict=True):
            states[item_id] = (
                {"status": "unknown", "ver": None, "meta": None}
                if path is None
                else by_path[str(path)].copy()
            )
        return {"at": time.time_ns() // 1_000_000, "states": states}
