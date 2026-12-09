"""Core file browser routes: listing, preview/download delivery, streamed upload, and folders.

Wire contract follows the legacy workspace: ``/api/list``, ``/api/upload?path=&name=`` (streamed
to a private temp file, published with a no-overwrite rename, auto-renamed on collision),
``/api/folders``, and ``/api/file`` with single-range requests, ETag revalidation and ``dl=1``.
"""

from __future__ import annotations

import os
from pathlib import Path

from tornado import iostream, web

from mpworkspace.files import (
    DEFAULT_DIRECTORY_SORT,
    DOWNLOAD_CHUNK_BYTES,
    UPLOAD_MAX_BYTES,
    FileService,
    UploadSession,
    parse_byte_range,
)
from mpworkspace.handler_base import BaseHandler

_SAME_PAGE_SITES = (None, "same-origin", "none")


class _FilesHandler(BaseHandler):
    """Rewrite listing alias: ``{"items": [...]}`` with nanosecond mtimes."""

    async def get(self) -> None:
        files: FileService = self.settings["workspace_files"]
        sort = self.get_query_argument("sort", DEFAULT_DIRECTORY_SORT)
        items = await self._run(lambda rel, s: files.list_dir(rel, sort=s), self._query_path(""), sort)
        self.write({"items": items})


class _ListHandler(BaseHandler):
    """Legacy listing: ``{"path", "entries": [{name, dir, size, mtime, cloud?}]}``."""

    async def get(self) -> None:
        files: FileService = self.settings["workspace_files"]
        rel = self.get_query_argument("path", "", strip=False)
        sort = self.get_query_argument("sort", DEFAULT_DIRECTORY_SORT)
        try:
            result = await self.settings["workspace_pool"].submit(files.list_legacy, rel, sort, timeout=15)
        except PermissionError:
            self.set_status(403)
            self.write({"error": "permission"})
            return
        except (ValueError, OSError):
            self.set_status(403)
            self.write({"error": "forbidden"})
            return
        self.write(result)


class _FileHandler(BaseHandler):
    """Preview and download delivery streamed in bounded chunks off the event loop."""

    async def get(self) -> None:
        files: FileService = self.settings["workspace_files"]
        pool = self.settings["workspace_pool"]
        raw_abs = self.get_query_argument("abs", "", strip=False)
        rel = self.get_query_argument("path", None, strip=False)
        if rel is None:
            rel = self.get_query_argument("rel", "", strip=False)
        site = self.request.headers.get("Sec-Fetch-Site")
        if self.get_query_argument("stat", "") == "1":
            self.write(await pool.submit(files.stat_token, rel, raw_abs, site, timeout=15))
            return
        target = await pool.submit(files.resolve_delivery_target, rel, raw_abs, site, timeout=15)
        if target is None:
            self.set_status(403)
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.finish("forbidden")
            return
        failure = await pool.submit(files.materialize_if_dataless, target, timeout=120)
        if failure is not None:
            self.set_status(502)
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.finish(failure)
            return
        download = self.get_query_argument("dl", "") == "1"
        plan = await pool.submit(files.delivery_plan, target, download, self.get_query_argument("as", ""), timeout=120)
        for name, value in plan["headers"].items():
            self.set_header(name, value)
        if plan.get("status", 200) == 200:
            files.bypass_stat_cache(target)
        else:
            self.set_status(plan["status"])
        if "body" in plan:
            self.finish(plan["body"])
            return
        await self._send_binary(Path(plan["path"]), plan["size"], plan.get("ver", ""))

    def _etag_match(self, etag: str) -> bool:
        header = self.request.headers.get("If-None-Match") or ""
        return any(token.strip() in ("*", etag, "W/" + etag) for token in header.split(",") if token.strip())

    async def _send_binary(self, path: Path, size: int, ver: str) -> None:
        self.set_header("Accept-Ranges", "bytes")
        if ver:
            etag = f'"{ver}"'
            self.set_header("ETag", etag)
            self.set_header("Cache-Control", "private, no-cache")
            if "Range" not in self.request.headers and self._etag_match(etag):
                self.set_status(304)
                self.finish()
                return
        byte_range = parse_byte_range(self.request.headers.get("Range"), size)
        if byte_range == "invalid":
            self.set_status(416)
            self.set_header("Content-Range", f"bytes */{size}")
            self.finish()
            return
        start, length = 0, size
        if byte_range is not None:
            start, end = byte_range
            length = end - start + 1
            self.set_status(206)
            self.set_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.set_header("Content-Length", str(length))
        await self._stream(path, start, length)
        self.finish()

    async def _stream(self, path: Path, start: int, length: int) -> None:
        pool = self.settings["workspace_pool"]
        handle = await pool.submit(open, path, "rb", timeout=15)
        try:
            if start:
                await pool.submit(handle.seek, start, timeout=15)
            remaining = length
            while remaining > 0:
                chunk = await pool.submit(handle.read, min(DOWNLOAD_CHUNK_BYTES, remaining), timeout=60)
                if not chunk:
                    break
                remaining -= len(chunk)
                self.write(chunk)
                try:
                    await self.flush()
                except iostream.StreamClosedError:
                    return
        finally:
            await pool.submit(handle.close, timeout=15)


@web.stream_request_body
class _UploadHandler(BaseHandler):
    """Stream the request body to a private temp file in the target folder; publish without overwrite."""

    _session: UploadSession | None = None
    _error: str | None = None

    def _prepare_body_buffer(self) -> None:
        if self.request.connection is not None:
            self.request.connection.set_max_body_size(UPLOAD_MAX_BYTES + 1024 * 1024)
        files: FileService = self.settings["workspace_files"]
        directory = self.get_query_argument("path", None, strip=False)
        name = self.get_query_argument("name", None, strip=False)
        if name is None:
            directory, name = os.path.split(self.get_query_argument("rel", "", strip=False))
        try:
            declared = int(self.request.headers.get("Content-Length") or 0)
        except ValueError:
            declared = 0
        try:
            self._session = files.begin_upload(directory or "", name or "", declared)
        except ValueError as exc:
            self._error = str(exc)

    def data_received(self, chunk: bytes) -> None:
        if self._error is not None or self._session is None:
            return
        try:
            self._session.write(chunk)
        except ValueError as exc:
            self._error = str(exc)
            self._session.abort()

    async def post(self) -> None:
        session = self._session
        if self._error is not None or session is None:
            if session is not None:
                session.abort()
            error = self._error or "path"
            self.set_status(413 if error in ("too_big", "no_space") else 400)
            self.write({"error": error})
            return
        try:
            receipt = await self.settings["workspace_pool"].submit(session.publish, timeout=120)
        except FileExistsError:
            self.set_status(409)
            self.write({"error": "name_taken"})
            return
        except ValueError as exc:
            self.set_status(400)
            self.write({"error": str(exc)})
            return
        except OSError:
            self.set_status(500)
            self.write({"error": "rename"})
            return
        self.settings["workspace_files"].invalidate_stat(receipt["path"])
        self.write({key: value for key, value in receipt.items() if key != "path"})

    def on_connection_close(self) -> None:
        if self._session is not None:
            self._session.abort()
        super().on_connection_close()

    def on_finish(self) -> None:
        if self._session is not None and not self._session.published:
            self._session.abort()


class _FolderCreateHandler(BaseHandler):
    """POST {rel, name}: create one folder beneath the docs root without following links."""

    _json_errors = True

    def _reject(self, status: int, why: str) -> None:
        self.set_status(status)
        self.write({"ok": False, "why": why})

    async def post(self) -> None:
        if self.request.headers.get("Sec-Fetch-Site") not in _SAME_PAGE_SITES:
            self._reject(403, "cross_site")
            return
        try:
            payload = self._json()
        except web.HTTPError:
            self._reject(400, "bad_json")
            return
        if not isinstance(payload, dict) or set(payload) != {"rel", "name"}:
            self._reject(400, "bad_params")
            return
        files: FileService = self.settings["workspace_files"]
        status, reply = await self.settings["workspace_pool"].submit(
            files.create_folder, payload["rel"], payload["name"], timeout=15)
        self.set_status(status)
        self.write(reply)


def file_routes() -> list[tuple]:
    """Return the core file browser route specs mounted by create_workspace_app."""
    return [
        (r"/api/list/?", _ListHandler),
        (r"/api/files/?", _FilesHandler),
        (r"/api/file/?", _FileHandler),
        (r"/api/upload/?", _UploadHandler),
        (r"/api/folders/?", _FolderCreateHandler),
    ]
