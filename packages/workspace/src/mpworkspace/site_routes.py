"""Page shell routes: landing page with asset version, static assets, version probe, exit reports."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
import errno
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
from typing import Any

from tornado import web

from mpcore.fs import file_lock, read_tail_lines, write_file_locked
from mpcore.scoped_fs import open_scoped_directory, open_scoped_regular, open_scoped_root, relative_parts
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
LAZY_ASSET_NAMES = (
    "mermaid.min.js",
    "pdf.mjs",
    "pdf.worker.mjs",
    "pdf_viewer.mjs",
    "addon-webgl.js",
    "xterm.js",
    "addon-fit.js",
    "addon-unicode11.js",
    "addon-web-links.js",
    "markdown-it.min.js",
    "katex.min.js",
    "katex.min.css",
    "mathlive.min.mjs",
    "mathsplit.js",
    "mathsplit.min.js",
    "pdf_viewer.css",
    "unified-latex.min.js",
    "control-panel.css",
    "translate.css",
    "explainer.css",
    "voice.css",
)
# Fetched by the OS or the service-worker registrar without credentials; brand assets only.
PUBLIC_STATIC_ASSETS = frozenset({
    "apple-touch-icon.png", "icon-192.png", "icon-512.png", "manifest.webmanifest", "sw.js",
    "entries/worker-entry.js",
})
SERVICE_WORKER_ASSETS = frozenset({"sw.js", "entries/worker-entry.js"})
_LONG_CACHE_SUFFIXES = (".woff2", ".woff", ".ttf", ".png", ".ico")
_STAMP_RE = re.compile(r'((?:src|href)=")(/static/([^"?#]+))(")')
_BODY_TAG_RE = re.compile(r"<body(\s[^>]*)?>", re.IGNORECASE)
_VERSION_TTL_SECONDS = 0.5
_STATIC_CACHE_MAX_FILE_BYTES = 4 * 1024 * 1024
_STATIC_CACHE_MAX_ENTRIES = 256
_STATIC_CACHE_MAX_TOTAL_BYTES = 32 * 1024 * 1024
PAGE_TEMPLATE = "index.html"
WINDOW_TEMPLATE = "window.html"


@dataclass(frozen=True)
class _WindowPage:
    """A detached panel window: body classes, entry module, panel stylesheets (rel, marker attribute)."""

    body_class: str
    entry: str
    styles: tuple[tuple[str, str], ...]


# Detached panel windows are their own page (window.html): no workspace layout to hide, the panel's
# stylesheets in <head> so the first paint is already the panel, and the window's own entry module.
# The marker attribute is the one the panel checks before injecting its stylesheet itself.
_WINDOW_PAGES: dict[str, _WindowPage] = {
    "svc": _WindowPage("win ws-service-window", "entries/detached-panel-entry.js",
                       (("control-panel/control-panel.css", "data-control-panel-css"),)),
    "code": _WindowPage("win win-code ws-code-window", "entries/detached-panel-entry.js",
                        (("control-panel/control-panel.css", "data-control-panel-css"),)),
    "explain": _WindowPage("win win-explain ws-explainer-window", "entries/detached-explainer-entry.js",
                           (("preview/preview.css", ""), ("vendor/dist/katex.min.css", ""),
                            ("explainer/explainer.css", "data-explainer-css"))),
}
# The preview popout is the workspace page itself (files + preview) without the terminal stylesheets.
_POP_BODY_CLASS = "pop"
_POP_STRIP_STYLES = ("vendor/dist/xterm.css", "vendor/dist/terminal-fonts.css")
_EXIT_KEEP = 500
_EXIT_NUMBERS = ("start", "last", "beats", "elements", "pages", "pages_total", "svgs", "units", "heap_mb",
                 "w", "h", "dpr", "gap")
_EXIT_STRINGS = {"kind": 12, "vis": 10, "file": 300, "view": 20, "pane": 16, "ua": 160}


def _content_type_for(rel_path: str) -> str:
    return STATIC_CONTENT_TYPES.get(Path(rel_path).suffix.lower()) or (
        mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
    )


def _compute_etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:24] + '"'


def _stat_and_read_scoped(
    root_fd: int,
    rel_path: str,
    cached: tuple[int, int, str, bytes, str] | None,
) -> tuple[bool, int, int, bytes | None]:
    """Safely walk and stat a contained regular file under ``root_fd``.

    Returns ``(cache_hit, mtime_ns, size, data)``. When ``cached`` matches the opened
    regular file's ``(mtime_ns, size)``, skips reading file bytes and returns
    ``(True, mtime_ns, size, None)``.
    """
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
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Expected a regular file")
        if cached is not None and cached[0] == info.st_mtime_ns and cached[1] == info.st_size:
            return True, info.st_mtime_ns, info.st_size, None
        return False, info.st_mtime_ns, info.st_size, handle.read()


class StaticAssets:
    """Contained static asset reader plus a bounded in-memory ETag/bytes cache and version digest."""

    def __init__(self, static_dir: Path) -> None:
        self._root = static_dir.resolve()
        self._fd: int | None = open_scoped_root(self._root)
        self._fd_gen = 0
        self._lock = threading.Lock()
        self._cached_at = 0.0
        self._version = ""
        self._stamps: dict[str, int] = {}
        # rel_path -> (mtime_ns, size, etag, data, content_type)
        self._file_cache: OrderedDict[str, tuple[int, int, str, bytes, str]] = OrderedDict()
        self._file_cache_bytes = 0

    def _clear_file_cache_locked(self) -> None:
        self._file_cache.clear()
        self._file_cache_bytes = 0

    def _reopen_if_replaced_locked(self, expected_gen: int | None = None) -> bool:
        """Reopen `self._fd` when `self._root` was replaced in place (e.g. `uv pip sync` reinstall)."""
        if self._fd is None:
            return False
        if expected_gen is not None and self._fd_gen != expected_gen:
            return True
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
        self._fd_gen += 1
        self._cached_at = 0.0
        self._clear_file_cache_locked()
        os.close(old_fd)
        return True

    def _acquire_read_snapshot(self, rel_path: str) -> tuple[int, int, tuple[int, int, str, bytes, str] | None]:
        with self._lock:
            if self._fd is None:
                raise ValueError("Static asset reader is closed.")
            dup_fd = os.dup(self._fd)
            gen = self._fd_gen
            cached = self._file_cache.get(rel_path)
            if cached is not None:
                self._file_cache.move_to_end(rel_path)
            return dup_fd, gen, cached

    def _store_cache_entry(self, rel_path: str, gen: int, entry: tuple[int, int, str, bytes, str]) -> None:
        size = entry[1]
        if size > _STATIC_CACHE_MAX_FILE_BYTES:
            return
        with self._lock:
            if self._fd is None or self._fd_gen != gen:
                return
            previous = self._file_cache.pop(rel_path, None)
            if previous is not None:
                self._file_cache_bytes -= previous[1]
            self._file_cache[rel_path] = entry
            self._file_cache_bytes += size
            while (
                len(self._file_cache) > _STATIC_CACHE_MAX_ENTRIES
                or self._file_cache_bytes > _STATIC_CACHE_MAX_TOTAL_BYTES
            ):
                _, evicted = self._file_cache.popitem(last=False)
                self._file_cache_bytes -= evicted[1]

    def read_cached(self, rel_path: str) -> tuple[bytes, str, str]:
        """Return ``(bytes, content_type, etag)`` with lock-free disk I/O and SHA-256 caching."""
        content_type = _content_type_for(rel_path)
        for attempt in range(2):
            dup_fd, gen, cached = self._acquire_read_snapshot(rel_path)
            try:
                hit, mtime_ns, size, data = _stat_and_read_scoped(dup_fd, rel_path, cached)
            except FileNotFoundError:
                if attempt == 0:
                    with self._lock:
                        reopened = self._reopen_if_replaced_locked(expected_gen=gen)
                    if reopened:
                        continue
                with self._lock:
                    stale = self._file_cache.pop(rel_path, None)
                    if stale is not None:
                        self._file_cache_bytes -= stale[1]
                raise
            finally:
                os.close(dup_fd)
            if hit and cached is not None:
                return cached[3], cached[4], cached[2]
            assert data is not None
            etag = _compute_etag(data)
            self._store_cache_entry(rel_path, gen, (mtime_ns, size, etag, data, content_type))
            return data, content_type, etag
        raise FileNotFoundError(rel_path)

    def read(self, rel_path: str) -> tuple[bytes, str]:
        """Return (bytes, content type) for a contained regular file (any extension, as legacy served)."""
        data, content_type, _ = self.read_cached(rel_path)
        return data, content_type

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
            self._clear_file_cache_locked()
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None


def _inject_body_class(html: str, class_name: str) -> str:
    def _replace_body(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        class_re = re.compile(r'(\bclass=")([^"]*)(")', re.IGNORECASE)
        if class_re.search(attrs):
            updated = class_re.sub(
                lambda m: f"{m.group(1)}{m.group(2)} {class_name}{m.group(3)}"
                if m.group(2).strip()
                else f"{m.group(1)}{class_name}{m.group(3)}",
                attrs,
                count=1,
            )
            return f"<body{updated}>"
        return f'<body class="{class_name}"{attrs}>'

    return _BODY_TAG_RE.sub(_replace_body, html, count=1)


def _strip_stylesheet_links(html: str, rel_paths: tuple[str, ...]) -> str:
    result = html
    for rel in rel_paths:
        pattern = re.compile(
            r'[ \t]*<link\b[^>]*\bhref="/static/'
            + re.escape(rel)
            + r'(?:\?[^"]*)?"[^>]*>\r?\n?',
            re.IGNORECASE,
        )
        result = pattern.sub("", result)
    return result


def _add_window_assets(html: str, window: _WindowPage) -> str:
    """Put the window's panel stylesheets at the end of <head> and its entry module at the end of <body>."""
    links = "".join(
        f'  <link rel="stylesheet" href="/static/{rel}"{" " + marker if marker else ""}>\n'
        for rel, marker in window.styles
    )
    script = f'  <script type="module" src="/static/{window.entry}"></script>\n'
    if "</head>" not in html or "</body>" not in html:
        raise ValueError("Window template needs a </head> and a </body>.")
    return html.replace("</head>", links + "</head>", 1).replace("</body>", script + "</body>", 1)


def page_template_for(page_mode: str) -> str:
    """The static template a page mode renders from: detached panel windows have their own page."""
    return WINDOW_TEMPLATE if page_mode in _WINDOW_PAGES else PAGE_TEMPLATE


def stamp_page_html(
    html: str,
    version: str,
    stamps: dict[str, int],
    *,
    capabilities: Mapping[str, Any] | None = None,
    page_mode: str = "",
) -> str:
    """Specialize a page template for its mode, append ?v=<mtime> to /static references, emit the
    versioned importmap and expose the page globals."""
    window = _WINDOW_PAGES.get(page_mode)
    if window is not None:
        html = _inject_body_class(_add_window_assets(html, window), window.body_class)
    elif page_mode == "pop":
        html = _strip_stylesheet_links(_inject_body_class(html, _POP_BODY_CLASS), _POP_STRIP_STYLES)

    def _stamp(match: re.Match[str]) -> str:
        stamp = stamps.get(match.group(3))
        if stamp is None:
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}?v={stamp}{match.group(4)}"

    stamped = _STAMP_RE.sub(_stamp, html)

    imports: dict[str, str] = {}
    lazy: dict[str, str] = {}
    for rel, stamp in sorted(stamps.items()):
        if rel not in SERVICE_WORKER_ASSETS and (rel.endswith(".js") or rel.endswith(".mjs")):
            imports[f"/static/{rel}"] = f"/static/{rel}?v={stamp}"
        name = rel.rsplit("/", 1)[-1]
        if name in LAZY_ASSET_NAMES and name not in lazy:
            lazy[name] = f"/static/{rel}?v={stamp}"

    head_parts: list[str] = []
    if imports:
        importmap_json = json.dumps({"imports": imports}, separators=(",", ":")).replace("</", "<\\/")
        head_parts.append(f'<script type="importmap">{importmap_json}</script>')
    inline_js = f"window.__ASSET_V={json.dumps(version)};window.__ASSET_URLS={json.dumps(lazy)};"
    if capabilities is not None:
        caps_json = json.dumps(dict(capabilities)).replace("</", "<\\/")
        inline_js += f"window.__CAPABILITIES__={caps_json};"
    head_parts.append(f"<script>{inline_js}</script>")
    injected = "".join(head_parts)
    return stamped.replace("</head>", injected + "</head>", 1) if "</head>" in stamped else injected + stamped


def _resolve_page_mode(handler: BaseHandler) -> str:
    win = handler.get_query_argument("win", "").strip()
    if win in ("svc", "code", "explain"):
        return win
    pop = handler.get_query_argument("pop", "").strip()
    if pop in ("1", "true"):
        return "pop"
    return ""


class LandingHandler(BaseHandler):
    _navigation = True

    async def get(self) -> None:
        assets: StaticAssets | None = self.settings.get("workspace_static")
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        if assets is None:
            self.write('<!doctype html><html lang="en"><meta charset="utf-8"><title>Workspace</title>'
                       '<main>Workspace</main></html>')
            return
        page_mode = _resolve_page_mode(self)
        data, _ = await self._run(assets.read, page_template_for(page_mode))
        version, stamps = await self._run(assets.version)
        capabilities: dict[str, Any] = {
            "bundles": sorted(self.settings.get("workspace_bundles", {})),
            "version": self.settings.get("workspace_version", ""),
        }
        ui_prefs_store = self.settings.get("workspace_ui_prefs")
        if ui_prefs_store is not None:
            ui_prefs, ui_prefs_rev = await self._run(ui_prefs_store.load)
            capabilities["ui_prefs"] = ui_prefs
            capabilities["ui_prefs_rev"] = ui_prefs_rev
        self.write(
            stamp_page_html(
                data.decode("utf-8"),
                version,
                stamps,
                capabilities=capabilities,
                page_mode=page_mode,
            )
        )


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
        data, content_type, etag = await self._run(assets.read_cached, rel_path)
        self.set_header("Content-Type", content_type)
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
