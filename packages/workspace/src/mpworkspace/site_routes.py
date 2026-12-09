"""Page shell routes: landing page with asset version, static assets, version probe, exit reports."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

from tornado import web

from mpcore.fs import file_lock, read_tail_lines, write_file_locked
from mpcore.scoped_fs import open_scoped_root, read_scoped_asset
from mpworkspace.files import parse_byte_range
from mpworkspace.handler_base import BaseHandler

STATIC_CONTENT_TYPES: dict[str, str] = {
    ".js": "application/javascript; charset=UTF-8",
    ".mjs": "application/javascript; charset=UTF-8",
    ".css": "text/css; charset=UTF-8",
    ".html": "text/html; charset=UTF-8",
    ".json": "application/json; charset=UTF-8",
    ".webmanifest": "application/manifest+json; charset=UTF-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".map": "application/json; charset=UTF-8",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=UTF-8",
}
# Lazily loaded assets the page looks up by basename in window.__ASSET_URLS (legacy contract).
LAZY_ASSET_NAMES = ("mermaid.min.js", "pdf.mjs", "pdf.worker.mjs", "pdf_viewer.mjs", "addon-webgl.js")
# Fetched by the OS or the service-worker registrar without credentials; brand assets only.
PUBLIC_STATIC_ASSETS = frozenset({
    "apple-touch-icon.png", "icon-192.png", "icon-512.png", "manifest.webmanifest", "sw.js",
    "entries/worker-entry.js",
})
SERVICE_WORKER_ASSETS = frozenset({"sw.js", "entries/worker-entry.js"})
_LONG_CACHE_SUFFIXES = (".woff2", ".woff", ".ttf", ".png", ".ico")
_STAMP_RE = re.compile(r'((?:src|href)=")(/static/([^"?#]+))(")')
_VERSION_TTL_SECONDS = 0.5
_EXIT_KEEP = 500
_EXIT_NUMBERS = ("start", "last", "beats", "elements", "pages", "pages_total", "svgs", "units", "heap_mb",
                 "w", "h", "dpr", "gap")
_EXIT_STRINGS = {"kind": 12, "vis": 10, "file": 300, "view": 20, "pane": 16, "ua": 160}


class StaticAssets:
    """Contained static asset reader plus a cached content version over every asset's stat."""

    def __init__(self, static_dir: Path) -> None:
        self._root = static_dir.resolve()
        self._fd: int | None = open_scoped_root(self._root)
        self._lock = threading.Lock()
        self._cached_at = 0.0
        self._version = ""
        self._stamps: dict[str, int] = {}

    def _reopen_if_replaced_locked(self) -> bool:
        """Reopen `self._fd` when `self._root` was replaced in place (e.g. `uv pip sync` reinstall)."""
        if self._fd is None:
            return False
        try:
            cur = os.fstat(self._fd)
            disk = os.stat(self._root)
        except OSError:
            return False
        if (cur.st_dev, cur.st_ino) == (disk.st_dev, disk.st_ino):
            return False
        try:
            new_fd = open_scoped_root(self._root)
        except OSError:
            return False
        old_fd = self._fd
        self._fd = new_fd
        self._cached_at = 0.0
        os.close(old_fd)
        return True

    def read(self, rel_path: str) -> tuple[bytes, str]:
        """Return (bytes, content type) for a contained regular file (any extension, as legacy served)."""
        content_type = STATIC_CONTENT_TYPES.get(Path(rel_path).suffix.lower()) or (
            mimetypes.guess_type(rel_path)[0] or "application/octet-stream")
        with self._lock:
            if self._fd is None:
                raise ValueError("Static asset reader is closed.")
            try:
                return read_scoped_asset(self._fd, rel_path), content_type
            except FileNotFoundError:
                if not self._reopen_if_replaced_locked():
                    raise
                return read_scoped_asset(self._fd, rel_path), content_type

    def version(self) -> tuple[str, dict[str, int]]:
        """Return (digest over relpath/mtime/size of all assets, per-asset mtime stamps), TTL-cached."""
        with self._lock:
            if self._version and time.monotonic() - self._cached_at < _VERSION_TTL_SECONDS:
                return self._version, self._stamps
            self._reopen_if_replaced_locked()
        digest = hashlib.sha256()
        stamps: dict[str, int] = {}
        for dirpath, dirnames, filenames in os.walk(self._root, followlinks=False):
            dirnames.sort()
            for name in sorted(filenames):
                path = Path(dirpath) / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                rel = path.relative_to(self._root).as_posix()
                stamps[rel] = info.st_mtime_ns // 1_000_000_000
                digest.update(f"{rel}\0{info.st_mtime_ns}\0{info.st_size}\n".encode("utf-8", "surrogateescape"))
        version = digest.hexdigest()[:16]
        with self._lock:
            self._version, self._stamps, self._cached_at = version, stamps, time.monotonic()
        return version, stamps

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None


def stamp_index_html(html: str, version: str, stamps: dict[str, int]) -> str:
    """Append ?v=<mtime> to /static references; expose window.__ASSET_V and window.__ASSET_URLS (lazy assets)."""
    def _stamp(match: re.Match[str]) -> str:
        stamp = stamps.get(match.group(3))
        if stamp is None:
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}?v={stamp}{match.group(4)}"

    stamped = _STAMP_RE.sub(_stamp, html)
    lazy: dict[str, str] = {}
    for rel, stamp in sorted(stamps.items()):
        name = rel.rsplit("/", 1)[-1]
        if name in LAZY_ASSET_NAMES and name not in lazy:
            lazy[name] = f"/static/{rel}?v={stamp}"
    script = f'<script>window.__ASSET_V={json.dumps(version)};window.__ASSET_URLS={json.dumps(lazy)};</script>'
    return stamped.replace("</head>", script + "</head>", 1) if "</head>" in stamped else script + stamped


class LandingHandler(BaseHandler):
    _navigation = True

    async def get(self) -> None:
        assets: StaticAssets | None = self.settings.get("workspace_static")
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        if assets is None:
            self.write('<!doctype html><html lang="en"><meta charset="utf-8"><title>Workspace</title>'
                       '<main>Workspace</main></html>')
            return
        data, _ = await self._run(assets.read, "index.html")
        version, stamps = await self._run(assets.version)
        self.write(stamp_index_html(data.decode("utf-8"), version, stamps))


class StaticHandler(BaseHandler):
    """Serve static assets; icons, the manifest and the service worker are public by design."""

    async def prepare(self) -> None:
        rel = self.path_args[0] if self.path_args else ""
        self._public = rel in PUBLIC_STATIC_ASSETS
        await super().prepare()

    async def _serve(self, rel_path: str, *, include_body: bool) -> None:
        assets: StaticAssets | None = self.settings.get("workspace_static")
        if assets is None:
            raise web.HTTPError(404)
        data, content_type = await self._run(assets.read, rel_path)
        self.set_header("Content-Type", content_type)
        etag = '"' + hashlib.sha256(data).hexdigest()[:24] + '"'
        if rel_path in SERVICE_WORKER_ASSETS:
            self.set_header("Service-Worker-Allowed", "/")
            self.set_header("Cache-Control", "no-cache")
        elif "v" in self.request.arguments:
            self.set_header("Cache-Control", "private, max-age=31536000, immutable")
        elif rel_path.startswith("fonts/") or rel_path.endswith(_LONG_CACHE_SUFFIXES):
            self.set_header("Cache-Control", "private, max-age=604800")
        else:
            self.set_header("Cache-Control", "no-cache")
        self.set_header("ETag", etag)
        if rel_path.lower().endswith(".svg"):
            self.set_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.set_header("Accept-Ranges", "bytes")
        if "Range" not in self.request.headers and etag in [
                tag.strip() for tag in self.request.headers.get("If-None-Match", "").split(",")]:
            self.set_status(304)
            return
        byte_range = parse_byte_range(self.request.headers.get("Range"), len(data))
        if byte_range == "invalid":
            self.set_status(416)
            self.set_header("Content-Range", f"bytes */{len(data)}")
            return
        if byte_range is not None:
            start, end = byte_range
            self.set_status(206)
            self.set_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            data = data[start:end + 1]
        self.set_header("Content-Length", str(len(data)))
        if include_body:
            self.write(data)

    async def get(self, rel_path: str) -> None:
        await self._serve(rel_path, include_body=True)

    async def head(self, rel_path: str) -> None:
        await self._serve(rel_path, include_body=False)


class VersionHandler(BaseHandler):
    """Asset version probe compared by the page on visibility change (stat only, never cached)."""

    async def get(self) -> None:
        assets: StaticAssets | None = self.settings.get("workspace_static")
        version = (await self._run(assets.version))[0] if assets is not None else ""
        self.write({"v": version, "version": self.settings["workspace_version"]})


def sanitize_exit_report(body: Any) -> dict[str, Any]:
    """Keep only whitelisted numeric and bounded string fields of a page exit report."""
    if not isinstance(body, dict):
        raise ValueError("Exit report must be a JSON object.")
    record: dict[str, Any] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    for key in _EXIT_NUMBERS:
        value = body.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e15:
            record[key] = round(value, 1) if isinstance(value, float) else value
    for key, limit in _EXIT_STRINGS.items():
        value = body.get(key)
        if isinstance(value, str):
            record[key] = value[:limit]
    return record


def append_exit_report(log_path: Path, record: dict[str, Any], *, keep: int = _EXIT_KEEP) -> None:
    """Append one JSON line under a lock, trimming to the newest ``keep`` lines past keep+100."""
    line = json.dumps(record, ensure_ascii=False) + "\n"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(log_path.parent / f".{log_path.name}.lock"):
        lines = read_tail_lines(log_path, max_bytes=4 * 1024 * 1024, max_lines=keep + 200) if log_path.exists() else []
        lines = [item for item in lines if item.strip()] + [line.rstrip("\n")]
        if len(lines) > keep + 100:
            lines = lines[-keep:]
        write_file_locked(log_path, ("\n".join(lines) + "\n").encode("utf-8"), mode="atomic", already_locked=True)


class ExitReportHandler(BaseHandler):
    """Record that the previous page instance ended without pagehide (iOS process kill evidence)."""

    async def post(self) -> None:
        try:
            record = sanitize_exit_report(self._json() if self._body else {})
        except ValueError:
            self.set_status(400)
            self.write({"error": "bad_request"})
            return
        log_path = self.settings["workspace_config"].state_dir / "exits.jsonl"
        await self._run(append_exit_report, log_path, record)
        uptime = round((record["last"] - record.get("start", record["last"])) / 1000) if "last" in record else "-"
        detail = {key: record[key] for key in (
            "kind", "file", "view", "pane", "elements", "pages", "pages_total", "svgs", "units", "heap_mb", "gap", "ua"
        ) if key in record}
        detail.update(state="foreground" if record.get("vis") == "visible" else "background", uptime_s=uptime)
        print(f"[workspace] unclean renderer exit {json.dumps(detail, ensure_ascii=True, separators=(',', ':'))}",
              file=sys.stderr, flush=True)
        self.write({"ok": True})


def site_routes(static_enabled: bool) -> list[tuple]:
    """Return landing, version, exit-report and (when configured) static asset routes."""
    routes: list[tuple] = [
        (r"/", LandingHandler),
        (r"/api/version/?", VersionHandler),
        (r"/api/diag/exit/?", ExitReportHandler),
    ]
    if static_enabled:
        routes.append((r"/static/(.+)", StaticHandler))
    return routes
