"""Live document adapters: PDF figure geometry, isolated raw views, ZIP exports, and the loopback hook gate."""

from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
from tempfile import TemporaryDirectory
import threading
import time
from typing import Any
from urllib.parse import quote, urlsplit
import zipfile

from mpcore.fs import resolve_within_root
from mpcore.process import ProcessResult, run_argv
from mpcore.scoped_fs import open_scoped_directory, open_scoped_regular, open_scoped_root
from mpdocuments._artifacts import _Runner
from mpdocuments.catalog import message
from mpdocuments.conversion import DocumentConverter

RAW_SANDBOX_CSP = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox"
RAW_MIME: dict[str, str] = {
    ".html": "text/html",
    ".htm": "text/html",
    ".xhtml": "application/xhtml+xml",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
}
RAW_CORS_EXTS: frozenset[str] = frozenset({".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".otf"})
DOCV_KIND: dict[str, str] = {
    ".html": "html",
    ".htm": "html",
    ".xhtml": "html",
    ".mhtml": "mhtml",
    ".mht": "mhtml",
    ".ipynb": "ipynb",
}

_RAW_ASSET_MAX_BYTES = 64 * 1024 * 1024

_ZIP_ENTRY_RE = re.compile(r"^[\w][\w./ -]{0,180}$")
_PDF_TOKEN_RE = re.compile(rb"(q|Q|cm|Do|/[A-Za-z0-9#_.-]+|[-+]?[\d.]+)")

class LiveOpError(ValueError):
    """Typed error carrying an HTTP status code and machine-readable code for document routes."""

    def __init__(self, status_code: int, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.status_code = int(status_code)
        self.code = str(code)
        self.detail = str(detail)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class RawViewTokenStore:
    """HMAC-SHA256 token minter/verifier bound to canonical relative path, mtime_ns, and expiry."""

    def __init__(
        self,
        secret: bytes,
        ttl_s: float = 86_400.0,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(secret, bytes) or not secret:
            raise ValueError("secret must be non-empty bytes")
        if isinstance(ttl_s, bool) or ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self._key = hmac.new(secret, b"raw-token-v1", hashlib.sha256).digest()
        self._ttl_s = float(ttl_s)
        self._clock = clock

    def mint(self, canonical_rel: str, mtime_ns: int) -> str:
        """Mint an HMAC-SHA256 token bound to (canonical_rel, mtime_ns, expiry)."""
        if not isinstance(canonical_rel, str) or not canonical_rel or "\x00" in canonical_rel or "\\" in canonical_rel:
            raise ValueError("canonical_rel must be a clean relative path")
        if type(mtime_ns) is not int or mtime_ns < 0:
            raise ValueError("mtime_ns must be a non-negative integer")
        expiry = int(self._clock() + self._ttl_s)
        payload = json.dumps(
            {"r": canonical_rel, "m": mtime_ns, "x": expiry},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        sig = hmac.new(self._key, payload, hashlib.sha256).digest()
        return f"{_b64u(payload)}.{_b64u(sig)}"

    def verify(self, token: str) -> dict[str, Any] | None:
        """Verify HMAC signature and expiry, returning the decoded claim dict or None."""
        if not isinstance(token, str) or "." not in token:
            return None
        try:
            payload_b64, sig_b64 = token.split(".", 1)
            payload = base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4))
            expected_sig = _b64u(hmac.new(self._key, payload, hashlib.sha256).digest())
            if not hmac.compare_digest(sig_b64, expected_sig):
                return None
            claims = json.loads(payload)
            if not isinstance(claims, dict):
                return None
            if not isinstance(claims.get("r"), str) or type(claims.get("m")) is not int:
                return None
            if int(claims.get("x", 0)) < self._clock():
                return None
            return claims
        except Exception:
            return None

    def issue_view(
        self,
        docs_root: Path,
        rel_path: str,
        *,
        converter: DocumentConverter,
        ensure_local: Callable[[Path], None] | None = None,
    ) -> dict[str, Any]:
        """Validate a viewable document, materialize it, pre-convert MHTML/notebook sources, and mint a raw URL."""
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise LiveOpError(400, "bad_request", "path")
        try:
            target = resolve_within_root(docs_root, rel_path)
        except ValueError as exc:
            raise LiveOpError(400, "bad_request", "path") from exc
        ext = target.suffix.lower()
        kind = DOCV_KIND.get(ext)
        if kind is None or not target.is_file():
            raise LiveOpError(400, "bad_request", "path")
        root_real = Path(os.path.realpath(docs_root))
        canon = target.relative_to(root_real).as_posix()
        if ensure_local is not None:
            ensure_local(target)
        if kind == "mhtml":
            converter.convert(canon, "mhtml_html")
        elif kind == "ipynb":
            converter.convert(canon, "notebook_html")
        st = target.stat()
        ver = f"{st.st_mtime_ns}-{st.st_size}"
        meta = f"{st.st_dev}-{st.st_ino}-{st.st_mtime_ns}-{st.st_ctime_ns}-{st.st_size}"
        tok = self.mint(canon, st.st_mtime_ns)
        return {
            "kind": kind,
            "url": f"/api/raw/{tok}/{quote(canon, safe='/')}",
            "ver": ver,
            "meta": meta,
        }

    @staticmethod
    def _read_scoped_regular_bounded(root_real: Path, rel_parts: tuple[str, ...]) -> tuple[bytes, os.stat_result]:
        if not rel_parts or any(part in ("", ".", "..") for part in rel_parts):
            raise LiveOpError(403, "forbidden", "invalid asset path")
        try:
            root_fd = open_scoped_root(root_real)
        except (OSError, ValueError) as exc:
            raise LiveOpError(403, "forbidden", "invalid root") from exc
        try:
            parent_fd = open_scoped_directory(rel_parts[:-1], dir_fd=root_fd, create=False)
            try:
                file_fd = open_scoped_regular(rel_parts[-1], dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
        except (OSError, ValueError) as exc:
            raise LiveOpError(403, "forbidden", "missing or unsafe asset") from exc
        finally:
            os.close(root_fd)
        with os.fdopen(file_fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if st.st_size > _RAW_ASSET_MAX_BYTES:
                raise LiveOpError(413, "too_large", "asset exceeds size limit")
            data = handle.read(_RAW_ASSET_MAX_BYTES + 1)
            if len(data) > _RAW_ASSET_MAX_BYTES:
                raise LiveOpError(413, "too_large", "asset exceeds size limit")
            return data, st

    def resolve_raw_asset(
        self,
        docs_root: Path,
        token: str,
        req_path: str,
        *,
        converter: DocumentConverter,
        ensure_local: Callable[[Path], None] | None = None,
    ) -> tuple[bytes, str, bool]:
        """Verify token + mtime + sibling confinement and return (bytes, content_type, is_entry)."""
        claims = self.verify(token)
        if claims is None or not isinstance(req_path, str) or "\x00" in req_path or "\\" in req_path:
            raise LiveOpError(403, "forbidden", "invalid or expired token")
        root_real = Path(os.path.realpath(docs_root))
        try:
            entry = resolve_within_root(root_real, claims["r"])
            target = resolve_within_root(root_real, req_path)
        except ValueError as exc:
            raise LiveOpError(403, "forbidden", "path outside root") from exc
        entry_parts = entry.relative_to(root_real).parts
        target_parts = target.relative_to(root_real).parts

        # Materialize the entry BEFORE opening it so an iCloud-evicted HTML/MHTML/ipynb entry
        # downloads instead of failing open_scoped_regular with EDEADLK (which becomes 403).
        if ensure_local is not None:
            ensure_local(entry)

        # Open and stat entry via O_DIRECTORY|O_NOFOLLOW + O_NOFOLLOW to avoid TOCTOU.
        try:
            root_fd = open_scoped_root(root_real)
        except (OSError, ValueError) as exc:
            raise LiveOpError(403, "forbidden", "invalid root") from exc
        try:
            entry_parent_fd = open_scoped_directory(entry_parts[:-1], dir_fd=root_fd, create=False)
            try:
                entry_fd = open_scoped_regular(entry_parts[-1], dir_fd=entry_parent_fd)
            finally:
                os.close(entry_parent_fd)
            try:
                entry_stat = os.fstat(entry_fd)
            finally:
                os.close(entry_fd)
        except (OSError, ValueError) as exc:
            raise LiveOpError(403, "forbidden", "missing asset") from exc
        finally:
            os.close(root_fd)

        if entry_stat.st_mtime_ns != claims["m"]:
            raise LiveOpError(403, "forbidden", "entry changed since token issued")

        ext = target.suffix.lower()
        is_entry = target == entry
        if not is_entry:
            if ext not in RAW_MIME:
                raise LiveOpError(403, "forbidden", "disallowed asset extension")
            entry_dir = entry.parent
            if entry_dir == root_real:
                stem = entry.stem
                allowed_dirs = (root_real / f"{stem}_files", root_real / f"{stem}.files")
            else:
                allowed_dirs = (entry_dir,)
            allowed = False
            for base in allowed_dirs:
                try:
                    target.relative_to(base)
                    allowed = True
                    break
                except ValueError:
                    continue
            if not allowed:
                raise LiveOpError(403, "forbidden", "sibling asset outside entry scope")
            if ensure_local is not None:
                ensure_local(target)

        kind = DOCV_KIND.get(ext) if is_entry else None
        if kind == "mhtml":
            artifact = converter.convert(entry.relative_to(root_real).as_posix(), "mhtml_html")
            art_path = Path(artifact.path).resolve()
            data, _ = self._read_scoped_regular_bounded(art_path.parent, (art_path.name,))
            return data, "text/html; charset=utf-8", True
        if kind == "ipynb":
            artifact = converter.convert(entry.relative_to(root_real).as_posix(), "notebook_html")
            art_path = Path(artifact.path).resolve()
            data, _ = self._read_scoped_regular_bounded(art_path.parent, (art_path.name,))
            return data, "text/html; charset=utf-8", True

        if is_entry and ext not in DOCV_KIND:
            raise LiveOpError(403, "forbidden", "unsupported entry type")
        ctype = RAW_MIME.get(ext)
        if ctype is None:
            raise LiveOpError(403, "forbidden", "disallowed asset extension")
        data, _ = self._read_scoped_regular_bounded(root_real, target_parts)
        if ctype == "text/html" and b"charset" not in data[:4096].lower():
            try:
                data.decode("utf-8")
                ctype = "text/html; charset=utf-8"
            except UnicodeDecodeError:
                pass
        return data, ctype, is_entry


@dataclass(frozen=True)
class _ZipRecord:
    filename: str
    blob: bytes
    created_at: float


class ExportZipStore:
    """In-memory bounded ZIP builder issuing atomic one-time download tokens."""

    def __init__(
        self,
        max_entries: int = 5,
        ttl_s: float = 600.0,
        max_files: int = 2000,
        max_total_bytes: int = 50 * 1024 * 1024,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_s = float(ttl_s)
        self._max_files = max(1, int(max_files))
        self._max_total_bytes = max(1, int(max_total_bytes))
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, _ZipRecord] = {}

    @staticmethod
    def _clean_entry_path(raw_path: Any) -> str:
        if not isinstance(raw_path, str) or "\x00" in raw_path or "\\" in raw_path or raw_path.startswith("/"):
            raise LiveOpError(400, "bad_request", "invalid archive entry path")
        if not _ZIP_ENTRY_RE.fullmatch(raw_path):
            raise LiveOpError(400, "bad_request", "invalid archive entry path")
        parts = raw_path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise LiveOpError(400, "bad_request", "archive entry path contains traversal")
        return raw_path

    def create(self, files: Sequence[Mapping[str, Any]], *, name: str = "translated") -> str:
        """Build a ZIP_DEFLATED archive in memory (legacy entry rules) and mint a one-time download token."""
        if not isinstance(files, Sequence) or isinstance(files, (str, bytes)) or not files:
            raise LiveOpError(400, "bad_request", "files required")
        clean_name = os.path.basename(str(name or "translated"))[:80] or "translated"
        clean_name += ".zip"

        items: list[tuple[str, bytes]] = []
        seen: set[str] = set()
        total = 0
        for entry in list(files)[:self._max_files]:
            if not isinstance(entry, Mapping):
                continue
            try:
                rel = self._clean_entry_path(entry.get("path"))
            except LiveOpError:
                raise LiveOpError(400, "bad_request", f"bad path: {str(entry.get('path'))[:60]}") from None
            if isinstance(entry.get("text"), str):
                data = entry["text"].encode("utf-8")
            elif isinstance(entry.get("b64"), str):
                b64_str = entry["b64"]
                if len(b64_str) > (((self._max_total_bytes - total) * 4) // 3) + 4:
                    raise LiveOpError(400, "too_large", message("export.too_large", max_mb=self._max_total_bytes // 1024 // 1024))
                try:
                    data = base64.b64decode(b64_str, validate=True)
                except ValueError:
                    raise LiveOpError(400, "bad_request", "bad base64") from None
            else:
                continue
            if rel.casefold() in seen:
                raise LiveOpError(400, "bad_request", "duplicate archive entry")
            seen.add(rel.casefold())
            total += len(data)
            if total > self._max_total_bytes:
                raise LiveOpError(400, "too_large", message("export.too_large", max_mb=self._max_total_bytes // 1024 // 1024))
            items.append((rel, data))
        if not items:
            raise LiveOpError(400, "bad_request", "no usable files")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for rel, data in items:
                archive.writestr(rel, data)
        blob = buf.getvalue()

        token = secrets.token_urlsafe(16)
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            self._entries[token] = _ZipRecord(filename=clean_name, blob=blob, created_at=now)
            while len(self._entries) > self._max_entries:
                oldest = next(iter(self._entries))
                self._entries.pop(oldest, None)
        return token

    def pop(self, token: str) -> tuple[str, bytes] | None:
        """Atomically pop and return (filename, zip_bytes) for an active token, or None."""
        if not isinstance(token, str) or not token:
            return None
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            rec = self._entries.pop(token, None)
            if rec is None:
                return None
            return rec.filename, rec.blob

    def _prune_locked(self, now: float) -> None:
        expired = [tok for tok, rec in self._entries.items() if now - rec.created_at > self._ttl_s]
        for tok in expired:
            self._entries.pop(tok, None)


def _ctm_mul(m: tuple[float, ...], n: tuple[float, ...]) -> tuple[float, ...]:
    a1, b1, c1, d1, e1, f1 = m
    a2, b2, c2, d2, e2, f2 = n
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _ctm_apply(m: tuple[float, ...], x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return a * x + c * y + e, b * x + d * y + f


def _pdf_placements(stream_bytes: bytes) -> list[tuple[str, tuple[float, ...]]]:
    stack: list[tuple[float, ...]] = []
    ctm: tuple[float, ...] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    out: list[tuple[str, tuple[float, ...]]] = []
    ops: list[bytes] = []
    for match in _PDF_TOKEN_RE.finditer(stream_bytes):
        tok = match.group(1)
        if tok == b"q":
            stack.append(ctm)
            ops.clear()
        elif tok == b"Q":
            ctm = stack.pop() if stack else (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
            ops.clear()
        elif tok == b"cm":
            if len(ops) >= 6:
                try:
                    ctm = _ctm_mul(tuple(float(x) for x in ops[-6:]), ctm)
                except ValueError:
                    pass
            ops.clear()
        elif tok == b"Do":
            if ops and ops[-1].startswith(b"/"):
                out.append((ops[-1][1:].decode("latin-1"), ctm))
            ops.clear()
        else:
            ops.append(tok)
            if len(ops) > 8:
                ops = ops[-8:]
    return out


def _qpdf_val(objs: Mapping[str, Any], ref: Any) -> Any:
    entry = objs.get(f"obj:{ref}") if isinstance(ref, str) else None
    if not isinstance(entry, Mapping):
        return None
    if "value" in entry:
        return entry["value"]
    stream = entry.get("stream")
    return stream.get("dict") if isinstance(stream, Mapping) else None


def _qpdf_deref(objs: Mapping[str, Any], value: Any) -> Any:
    return _qpdf_val(objs, value) if isinstance(value, str) and value.endswith(" R") else value


def _merge_figure_rects(rects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for rect in sorted(rects, key=lambda r: (r["page"], r["top"], r["left"])):
        prev = merged[-1] if merged else None
        if prev and prev["page"] == rect["page"]:
            a0, a1 = prev["top"], prev["top"] + prev["height"]
            b0, b1 = rect["top"], rect["top"] + rect["height"]
            overlap = min(a1, b1) - max(a0, b0)
            if overlap > 0.5 * min(prev["height"], rect["height"]):
                x0 = min(prev["left"], rect["left"])
                x1 = max(prev["left"] + prev["width"], rect["left"] + rect["width"])
                prev["left"] = round(x0, 2)
                prev["width"] = round(x1 - x0, 2)
                prev["top"] = round(min(a0, b0), 2)
                prev["height"] = round(max(a1, b1) - min(a0, b0), 2)
                continue
        merged.append(dict(rect))
    return merged


def _parse_and_resolve_pdf(
    docs_root: Path,
    rel_path: str,
) -> tuple[Path, str]:
    try:
        target = resolve_within_root(docs_root, rel_path)
    except ValueError as exc:
        raise LiveOpError(400, "bad_request", "invalid pdf path") from exc
    try:
        with open(target, "rb") as handle:
            magic = handle.read(5) if target.is_file() else b""
    except OSError:
        magic = b""
    if magic != b"%PDF-":
        raise LiveOpError(400, "bad_request", "path must be an existing PDF")
    root_real = Path(os.path.realpath(docs_root))
    return root_real, target.relative_to(root_real).as_posix()


_FIGBOX_STREAM_CHUNK = 150
_FIGBOX_MAX_OUTPUT_BYTES = 32 * 1024 * 1024
_FIGBOX_CACHE_CAP = 32
_QPDF_OK_CODES = frozenset({0, 3})
_FIGBOX_CACHE_LOCK = threading.Lock()
_FIGBOX_CACHE: OrderedDict[tuple[str, int, int], list[dict[str, Any]]] = OrderedDict()


def _qpdf_obj_arg(cid: str) -> str:
    parts = cid.split()
    if len(parts) >= 2 and parts[1].isdigit():
        return f"{parts[0]},{parts[1]}"
    return parts[0]


def _run_qpdf(runner: _Runner, argv: list[str], *, cwd: Path, timeout: float) -> ProcessResult:
    if runner is run_argv:
        return run_argv(argv, cwd=cwd, timeout=timeout, max_output_bytes=_FIGBOX_MAX_OUTPUT_BYTES)
    return runner(argv, cwd=cwd, timeout=timeout)


def _fetch_qpdf_streams(
    staged_pdf: Path,
    cids: Sequence[str],
    *,
    work_dir: Path,
    runner: _Runner,
    timeout: float,
) -> dict[str, bytes]:
    unique = list(dict.fromkeys(cids))
    if not unique:
        return {}
    streams: dict[str, bytes] = {}
    for start in range(0, len(unique), _FIGBOX_STREAM_CHUNK):
        chunk = unique[start:start + _FIGBOX_STREAM_CHUNK]
        ok = False
        argv = [
            "qpdf",
            "--json=2",
            "--json-key=qpdf",
            "--json-stream-data=inline",
            *("--json-object=" + _qpdf_obj_arg(cid) for cid in chunk),
            "--",
            str(staged_pdf),
        ]
        try:
            res = _run_qpdf(runner, argv, cwd=work_dir, timeout=timeout)
            if not res.timed_out and res.returncode in _QPDF_OK_CODES and res.stdout:
                qobjs = json.loads(res.stdout.decode("utf-8", errors="replace"))["qpdf"][1]
                for cid in chunk:
                    entry = qobjs.get(f"obj:{cid}")
                    stream = entry.get("stream") if isinstance(entry, Mapping) else None
                    data = stream.get("data") if isinstance(stream, Mapping) else None
                    if isinstance(data, str):
                        streams[cid] = base64.b64decode(data)
                ok = True
        except Exception:
            ok = False
        if not ok:
            for cid in chunk:
                try:
                    single = _run_qpdf(
                        runner,
                        ["qpdf", f"--show-object={cid.split()[0]}", "--filtered-stream-data", "--", str(staged_pdf)],
                        cwd=work_dir,
                        timeout=timeout,
                    )
                    if not single.timed_out and single.returncode in _QPDF_OK_CODES and single.stdout:
                        streams[cid] = single.stdout
                except Exception:
                    continue
    return streams


def extract_pdf_figboxes(
    docs_root: Path,
    rel_path: str,
    *,
    runner: _Runner = run_argv,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Extract PDF XObject figure bounding boxes in page percentages using two-pass qpdf --json=2."""
    root_real, canon = _parse_and_resolve_pdf(docs_root, rel_path)
    rel_parts = tuple(canon.split("/"))
    if runner is run_argv and shutil.which("qpdf") is None:
        return {"ok": False, "why": "qpdf", "boxes": []}

    # Verify regular non-symlink PDF via O_DIRECTORY|O_NOFOLLOW + O_NOFOLLOW and stage a copy for qpdf.
    try:
        root_fd = open_scoped_root(root_real)
    except (OSError, ValueError) as exc:
        raise LiveOpError(400, "bad_request", "invalid pdf root") from exc
    try:
        parent_fd = open_scoped_directory(rel_parts[:-1], dir_fd=root_fd, create=False)
        try:
            pdf_fd = open_scoped_regular(rel_parts[-1], dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    except (OSError, ValueError) as exc:
        raise LiveOpError(400, "bad_request", "path must be a regular non-symlink PDF") from exc
    finally:
        os.close(root_fd)

    with os.fdopen(pdf_fd, "rb") as src_handle:
        st = os.fstat(src_handle.fileno())
        cache_key = (str(root_real / canon), st.st_mtime_ns, st.st_size)
        if runner is run_argv:
            with _FIGBOX_CACHE_LOCK:
                cached = _FIGBOX_CACHE.get(cache_key)
                if cached is not None:
                    _FIGBOX_CACHE.move_to_end(cache_key)
                    return {"ok": True, "boxes": [dict(box) for box in cached]}
        with TemporaryDirectory(prefix="mpdoc-figbox-") as scratch:
            work_dir = Path(scratch).resolve()
            staged_pdf = work_dir / "input.pdf"
            with staged_pdf.open("xb") as dst_handle:
                shutil.copyfileobj(src_handle, dst_handle)
            # Pass 1: metadata only (never --json-stream-data=inline so embedded images never bloat stdout).
            pass1_argv = [
                "qpdf",
                "--json=2",
                "--json-key=pages",
                "--json-key=qpdf",
                "--",
                str(staged_pdf),
            ]
            try:
                res = _run_qpdf(runner, pass1_argv, cwd=work_dir, timeout=timeout)
            except FileNotFoundError:
                return {"ok": False, "why": "qpdf", "boxes": []}
            if res.timed_out or res.returncode not in _QPDF_OK_CODES or not res.stdout:
                return {"ok": False, "why": "error", "boxes": []}
            try:
                doc = json.loads(res.stdout.decode("utf-8", errors="replace"))
                pages = doc.get("pages") or []
                qpdf_section = doc["qpdf"]
                objs = qpdf_section[1] if isinstance(qpdf_section, list) and len(qpdf_section) > 1 else {}
            except Exception:
                return {"ok": False, "why": "error", "boxes": []}

            candidates: list[tuple[Any, Mapping[str, Any], float, float, list[str]]] = []
            need_cids: list[str] = []
            for pg in pages:
                if not isinstance(pg, Mapping):
                    continue
                page_obj = _qpdf_val(objs, pg.get("object"))
                if not isinstance(page_obj, Mapping):
                    continue
                resources = _qpdf_deref(objs, page_obj.get("/Resources"))
                xobjects = _qpdf_deref(objs, resources.get("/XObject")) if isinstance(resources, Mapping) else None
                if not isinstance(xobjects, Mapping) or not xobjects:
                    continue
                mbox = _qpdf_deref(objs, page_obj.get("/MediaBox")) or [0, 0, 612, 792]
                try:
                    width = float(mbox[2]) - float(mbox[0])
                    height = float(mbox[3]) - float(mbox[1])
                except Exception:
                    continue
                if width <= 0 or height <= 0:
                    continue
                cids = [c for c in (pg.get("contents") or []) if isinstance(c, str) and c.strip()]
                if not cids:
                    continue
                candidates.append((pg.get("pageposfrom1"), xobjects, width, height, cids))
                need_cids.extend(cids)

            if not candidates:
                merged: list[dict[str, Any]] = []
            else:
                # Pass 2: fetch only page content streams in chunks (skipping embedded image XObjects).
                streams: dict[str, bytes] = {}
                missing_cids: list[str] = []
                for cid in need_cids:
                    entry = objs.get(f"obj:{cid}")
                    stream = entry.get("stream") if isinstance(entry, Mapping) else None
                    data_b64 = stream.get("data") if isinstance(stream, Mapping) else None
                    if isinstance(data_b64, str):
                        try:
                            streams[cid] = base64.b64decode(data_b64)
                            continue
                        except Exception:
                            pass
                    missing_cids.append(cid)
                if missing_cids:
                    streams.update(
                        _fetch_qpdf_streams(staged_pdf, missing_cids, work_dir=work_dir, runner=runner, timeout=timeout)
                    )

                rects: list[dict[str, Any]] = []
                for page_num, xobjects, width, height, cids in candidates:
                    body = b"".join(streams.get(cid, b"") for cid in cids)
                    if not body:
                        continue
                    for xname, ctm in _pdf_placements(body):
                        ref = xobjects.get(f"/{xname}")
                        xo = _qpdf_val(objs, ref) if isinstance(ref, str) else None
                        if not isinstance(xo, Mapping):
                            continue
                        raw_bb = _qpdf_deref(objs, xo.get("/BBox"))
                        try:
                            bb = [float(v) for v in raw_bb] if raw_bb else [0.0, 0.0, 1.0, 1.0]
                        except Exception:
                            bb = [0.0, 0.0, 1.0, 1.0]
                        pts = (
                            _ctm_apply(ctm, bb[0], bb[1]),
                            _ctm_apply(ctm, bb[2], bb[1]),
                            _ctm_apply(ctm, bb[2], bb[3]),
                            _ctm_apply(ctm, bb[0], bb[3]),
                        )
                        xs = [pt[0] for pt in pts]
                        ys = [pt[1] for pt in pts]
                        h_pct = 100.0 * (max(ys) - min(ys)) / height
                        if h_pct < 1.5:
                            continue
                        w_pct = 100.0 * (max(xs) - min(xs)) / width
                        if w_pct * h_pct / 100.0 >= 85.0:
                            continue
                        rects.append({
                            "page": page_num,
                            "left": round(max(0.0, 100.0 * min(xs) / width), 2),
                            "top": round(max(0.0, 100.0 * (height - max(ys)) / height), 2),
                            "width": round(min(100.0, w_pct), 2),
                            "height": round(min(100.0, h_pct), 2),
                        })
                merged = _merge_figure_rects(rects)

    if runner is run_argv:
        with _FIGBOX_CACHE_LOCK:
            dead = [k for k in _FIGBOX_CACHE if k[0] == cache_key[0] and k != cache_key]
            for k in dead:
                del _FIGBOX_CACHE[k]
            _FIGBOX_CACHE[cache_key] = [dict(box) for box in merged]
            _FIGBOX_CACHE.move_to_end(cache_key)
            while len(_FIGBOX_CACHE) > _FIGBOX_CACHE_CAP:
                _FIGBOX_CACHE.popitem(last=False)
    return {"ok": True, "boxes": merged}


def _is_loopback_host_header(host_raw: str | None) -> bool:
    if not isinstance(host_raw, str):
        return False
    raw = host_raw.strip()
    if not raw or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    if "/" in raw or "@" in raw or "\\" in raw or "?" in raw or "#" in raw:
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
        return False
    if not host or host.rstrip(".").lower() not in ("127.0.0.1", "localhost", "::1"):
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def check_loopback_hook_request(
    remote_ip: str | None,
    headers: Mapping[str, str],
    *,
    serve_entrance: bool = False,
) -> bool:
    """Return True strictly for direct loopback non-browser, non-proxied hook requests."""
    if serve_entrance or remote_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return False
    blocked_exact = frozenset({
        "origin",
        "referer",
        "forwarded",
        "via",
        "x-real-ip",
        "tailscale-user-login",
    })
    host_values: list[str] = []
    for key, val in headers.items():
        lower_key = key.lower()
        if (
            lower_key in blocked_exact
            or lower_key.startswith("x-forwarded-")
            or lower_key.startswith("sec-fetch-")
        ):
            return False
        if lower_key == "host":
            host_values.append(val)
    if len(host_values) != 1 or not _is_loopback_host_header(host_values[0]):
        return False
    return True
