"""Core file browser routes: listing, preview/download delivery, streamed upload, and folders.

Wire contract follows the legacy workspace: ``/api/list``, ``/api/upload?path=&name=`` (streamed
to a private temp file, published with a no-overwrite rename, auto-renamed on collision),
``/api/folders``, and ``/api/file`` with single-range requests, ETag revalidation and ``dl=1``.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import stat
from typing import Any

from tornado import iostream, web

from mpworkspace.files import (
    DEFAULT_DIRECTORY_SORT,
    DOWNLOAD_CHUNK_BYTES,
    UPLOAD_MAX_BYTES,
    FileService,
    UploadSession,
)
from mpworkspace.handler_base import BaseHandler, json_route, plan_byte_response

_SAME_PAGE_SITES = (None, "same-origin", "none")


async def _get_files(h: BaseHandler) -> dict[str, Any]:
    files: FileService = h.settings["workspace_files"]
    sort = h.get_query_argument("sort", DEFAULT_DIRECTORY_SORT)
    return {"items": await h._run(lambda rel, s: files.list_dir(rel, sort=s), h._query_path(""), sort)}


async def _get_list(h: BaseHandler) -> tuple[int, dict[str, Any]]:
    files: FileService = h.settings["workspace_files"]
    rel = h.get_query_argument("path", "", strip=False)
    sort = h.get_query_argument("sort", DEFAULT_DIRECTORY_SORT)
    try:
        return 200, await h.settings["workspace_pool"].submit(files.list_legacy, rel, sort, timeout=15)
    except PermissionError:
        return 403, {"error": "permission"}
    except (ValueError, OSError):
        return 403, {"error": "forbidden"}


_FilesHandler = json_route(BaseHandler, get=_get_files, name="_FilesHandler")
_ListHandler = json_route(BaseHandler, get=_get_list, name="_ListHandler")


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
        try:
            plan = await pool.submit(files.delivery_plan, target, download, self.get_query_argument("as", ""), timeout=120)
        except PermissionError:
            self.set_status(403)
            self.set_header("Content-Type", "text/plain; charset=utf-8")
            self.finish("forbidden")
            return
        for name, value in plan["headers"].items():
            self.set_header(name, value)
        if plan.get("status", 200) == 200:
            files.bypass_stat_cache(target)
        else:
            self.set_status(plan["status"])
        if "body" in plan:
            self.finish(plan["body"])
            return
        try:
            await self._send_binary(Path(plan["path"]), plan["size"], plan.get("ver", ""))
        except PermissionError:
            if not self._headers_written:
                self.set_status(403)
                self.set_header("Content-Type", "text/plain; charset=utf-8")
                self.finish("forbidden")

    async def _send_binary(self, path: Path, size: int, ver: str) -> None:
        etag = f'"{ver}"' if ver else None
        if etag:
            self.set_header("Cache-Control", "private, no-cache")
        status, extra_headers, window = plan_byte_response(size, etag, self.request.headers, weak_etag=True)
        for key, value in extra_headers.items():
            self.set_header(key, value)
        if status != 200:
            self.set_status(status)
        if window is None:
            self.finish()
            return
        start, length = window
        await self._stream(path, start, length)
        self.finish()

    @staticmethod
    def _open_regular(path: Path):
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PermissionError("not a regular file")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    async def _stream(self, path: Path, start: int, length: int) -> None:
        pool = self.settings["workspace_pool"]
        handle = await pool.submit(self._open_regular, path, timeout=15)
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
    """Stream the request body off-loop to a private temp file; publish with a single terminal owner."""

    _session: UploadSession | None = None
    _error: str | None = None
    _write_lock: asyncio.Lock | None = None
    _aborted = False

    async def prepare(self) -> None:
        if not await self._admit():
            return
        if self.request.connection is not None:
            self.request.connection.set_max_body_size(UPLOAD_MAX_BYTES + 1024 * 1024)
        self._write_lock = asyncio.Lock()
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
            self._session = await self.settings["workspace_pool"].submit(
                files.begin_upload, directory or "", name or "", declared, timeout=15,
            )
        except ValueError as exc:
            self._error = str(exc)

    def _schedule_abort(self) -> None:
        session, self._session = self._session, None
        if session is None or session.published or self._aborted:
            return
        self._aborted = True
        pool = self.settings["workspace_pool"]
        try:
            task = asyncio.get_running_loop().create_task(pool.submit(session.abort, timeout=15))
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        except RuntimeError:
            session.abort()

    async def data_received(self, chunk: bytes) -> None:
        if self._error is not None or self._session is None or self._aborted:
            return
        assert self._write_lock is not None
        async with self._write_lock:
            session = self._session
            if self._error is not None or session is None or self._aborted:
                return
            try:
                await self.settings["workspace_pool"].submit(session.write, chunk, timeout=60)
            except ValueError as exc:
                self._error = str(exc)
                self._schedule_abort()

    async def post(self) -> None:
        if self._write_lock is not None:
            async with self._write_lock:
                pass
        session = self._session
        if self._error is not None or session is None:
            self._schedule_abort()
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
        self._session = None
        self.settings["workspace_files"].invalidate_stat(receipt["path"])
        self.write({key: value for key, value in receipt.items() if key != "path"})

    def on_connection_close(self) -> None:
        self._schedule_abort()
        super().on_connection_close()

    def on_finish(self) -> None:
        self._schedule_abort()


async def _post_folder_create(handler: BaseHandler) -> tuple[int, dict[str, Any]]:
    if handler.request.headers.get("Sec-Fetch-Site") not in _SAME_PAGE_SITES:
        return 403, {"ok": False, "why": "cross_site"}
    try:
        payload = handler._json()
    except web.HTTPError:
        return 400, {"ok": False, "why": "bad_json"}
    if not isinstance(payload, dict) or set(payload) != {"rel", "name"}:
        return 400, {"ok": False, "why": "bad_params"}
    files: FileService = handler.settings["workspace_files"]
    return await handler.settings["workspace_pool"].submit(
        files.create_folder, payload["rel"], payload["name"], timeout=15,
    )


_FolderCreateHandler = json_route(
    BaseHandler, post=_post_folder_create, json_errors=True, name="_FolderCreateHandler",
)


def file_routes() -> list[tuple]:
    """Return the core file browser route specs mounted by create_workspace_app."""
    return [
        (r"/api/list/?", _ListHandler),
        (r"/api/files/?", _FilesHandler),
        (r"/api/file/?", _FileHandler),
        (r"/api/upload/?", _UploadHandler),
        (r"/api/folders/?", _FolderCreateHandler),
    ]
