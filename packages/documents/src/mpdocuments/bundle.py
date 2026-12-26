"""Opt-in Tornado workspace bundle exposing the legacy document, translation, figure, TeX, export, paste, and iCloud routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
import functools
import json
import logging
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from tornado import web

from mpcore.cache import WorkPool
from mpcore.http_guard import _normalize_origin
from mpcore.process import run_argv
from mpdocuments._artifacts import _Runner
from mpdocuments.catalog import message
from mpdocuments.conversion import DocumentConverter
from mpdocuments.figures import FigureCache
from mpdocuments.figvec import build_figvec, page_svg
from mpdocuments.furniture import MAX_PAGES, analyze_furniture
from mpdocuments.icloud import ICloudFetcher, default_hook_roots, exec_argv, format_hook_context, handle_pretooluse_hook
from mpdocuments.live_ops import (
    ExportZipStore,
    LiveOpError,
    RAW_CORS_EXTS,
    RAW_SANDBOX_CSP,
    RawViewTokenStore,
    check_loopback_hook_request,
    extract_pdf_figboxes,
)
from mpdocuments.paste import ClipboardImagePaster, ParkedImage, validate_paste
from mpdocuments.preview import DocumentPreview, PdfSource, PreviewError, epub_error
from mpdocuments.tex import TexBuilder, texbuild_cache_sweep
from mpdocuments.translate_client import DEFAULT_GATEWAY_URL, DEFAULT_MODEL, TranslateGatewayClient
from mpdocuments.translation import MAX_GET_KEYS, MAX_PURGE_KEYS, MAX_PUT_ITEMS, TranslationCacheStore
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig

_LOG = logging.getLogger("mpdocuments")
_PASTE_BODY_LIMIT = 25 * 1024 * 1024
_ZIP_BODY_LIMIT = 80 * 1024 * 1024
_HOOK_TIMEOUT_S = 40.0
_SVG_SANDBOX_CSP = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"


class DocumentsSettings(BaseModel):
    """Validated ``bundle_settings.documents`` mapping (every key optional)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    translate_url: str = DEFAULT_GATEWAY_URL
    translate_model: str = DEFAULT_MODEL
    translation_cache_max_mb: StrictInt = Field(default=200, ge=1, le=100_000)
    icloud_hook_roots: list[str] | None = None
    soffice: str | None = None
    nbconvert: list[str] | None = None
    latexmk: str | None = None
    pdftotext: str | None = None
    paste_helper: str | None = None
    swiftc: str = "swiftc"
    frame_port: StrictInt | None = Field(default=None, ge=1, le=65535)
    frame_helper: str | None = None


def _attachment_header(filename: str) -> str:
    from urllib.parse import quote

    ascii_name = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "._ -")) else "_" for ch in filename)
    return f"attachment; filename=\"{ascii_name or 'download'}\"; filename*=UTF-8''{quote(filename, safe='')}"


class _ApiError(Exception):
    """A finished JSON error response: args are (status, payload)."""


class DocumentsBundle:
    """OptionalBundle mounting document preview, translation, PDF derivatives, TeX, export, paste, and iCloud routes."""

    name = "documents"

    def __init__(
        self,
        cache: TranslationCacheStore,
        *,
        owns_cache: bool = True,
        settings: DocumentsSettings | None = None,
        translate_client: TranslateGatewayClient | None = None,
        raw_tokens: RawViewTokenStore | None = None,
        export_store: ExportZipStore | None = None,
        runner: _Runner = run_argv,
        fetcher: ICloudFetcher | None = None,
        paster: ClipboardImagePaster | None = None,
        terminal_writer: Callable[[str], Any] | None = None,
        icloud_roots: Sequence[Path] | None = None,
        heavy_pool: WorkPool | None = None,
    ) -> None:
        self._cache = cache
        self._owns_cache = owns_cache
        self._settings = settings or DocumentsSettings()
        self._translate_client = translate_client
        self._raw_tokens = raw_tokens
        self._export_store = export_store if export_store is not None else ExportZipStore()
        self._runner = runner
        self._fetcher = fetcher if fetcher is not None else ICloudFetcher()
        self._owns_fetcher = fetcher is None
        self._paster = paster
        self._terminal_writer = terminal_writer
        self._icloud_roots = tuple(icloud_roots) if icloud_roots is not None else None
        self._heavy = heavy_pool if heavy_pool is not None else WorkPool(max_workers=4, queue_capacity=64)
        self._owns_heavy = heavy_pool is None
        self._components: dict[Path, tuple[DocumentConverter, FigureCache, TexBuilder, DocumentPreview]] = {}
        self._mounted: WorkspaceConfig | None = None

    @classmethod
    def from_workspace_config(cls, config: WorkspaceConfig, **overrides: Any) -> DocumentsBundle:
        """Build the bundle from ``bundle_settings.documents``; caches live under the workspace cache_dir."""
        raw = getattr(config, "bundle_settings", {}).get("documents", {})
        settings = DocumentsSettings.model_validate(dict(raw))
        cache_path = config.cache_dir / "translation.sqlite3"
        cache = TranslationCacheStore(cache_path,
                                      max_bytes=settings.translation_cache_max_mb * 1024 * 1024)
        legacy_tr = config.state_dir / "tr.db"
        if not cache_path.exists() and legacy_tr.is_file():
            try:
                cache.import_legacy(legacy_tr)
            except (OSError, ValueError) as exc:
                _LOG.warning("Skipped legacy translation import from %s: %s", legacy_tr, exc)
        roots = overrides.pop("icloud_roots", None)
        if roots is None and settings.icloud_hook_roots is not None:
            roots = [Path(os.path.expanduser(item)) for item in settings.icloud_hook_roots]
        return cls(cache, settings=settings, icloud_roots=roots, **overrides)

    @property
    def cache(self) -> TranslationCacheStore:
        """Return the underlying TranslationCacheStore instance."""
        return self._cache

    @property
    def fetcher(self) -> ICloudFetcher:
        """Return the iCloud fetcher used before every document read."""
        return self._fetcher

    icloud_context_formatter = staticmethod(format_hook_context)

    @property
    def translate_client(self) -> TranslateGatewayClient:
        """Return the configured TranslateGatewayClient, creating the configured loopback client lazily."""
        if self._translate_client is None:
            self._translate_client = TranslateGatewayClient(self._settings.translate_url,
                                                            self._settings.translate_model)
        return self._translate_client

    @property
    def export_store(self) -> ExportZipStore:
        """Return the in-memory bounded ZIP export token store."""
        return self._export_store

    def components(self, config: WorkspaceConfig) -> tuple[DocumentConverter, FigureCache, TexBuilder, DocumentPreview]:
        """Return (converter, figure cache, TeX builder, preview) bound to the config's docs root and cache dir."""
        docs_root = Path(os.path.realpath(config.docs_root))
        found = self._components.get(docs_root)
        if found is None:
            converter = DocumentConverter(docs_root, config.cache_dir, runner=self._runner,
                                          soffice=self._settings.soffice, nbconvert=self._settings.nbconvert,
                                          wrap=exec_argv)
            figures = FigureCache(docs_root, config.cache_dir, runner=self._runner)
            tex = TexBuilder(docs_root, config.cache_dir, runner=self._runner, wrap=exec_argv,
                             latexmk=self._settings.latexmk, pdftotext=self._settings.pdftotext)
            preview = DocumentPreview(docs_root, config.cache_dir, converter=converter, fetcher=self._fetcher,
                                      figure_cache=figures)
            found = (converter, figures, tex, preview)
            self._components[docs_root] = found
        return found

    def file_materializer(self, path: Path) -> None:
        """FileService materializer: download an iCloud placeholder; raises OSError with the raw failure reason."""
        error = self._fetcher.fetch_raw_error(path)
        if error:
            raise OSError(error.strip())

    def preview_converters(self, config: WorkspaceConfig) -> dict[str, Callable[[Path], tuple[Path | bytes, str]]]:
        """FileService preview converters: Office ``as=pdf`` (streamed Path) and EPUB-to-Markdown (bytes)."""
        converter, _, _, _ = self.components(config)

        def office_pdf(target: Path) -> tuple[Path, str]:
            try:
                artifact = converter.convert_path(target, "office_pdf")
            except (RuntimeError, ValueError, TimeoutError) as exc:
                raise PreviewError(502, str(exc)) from exc
            return Path(artifact.path), "application/pdf"

        def epub(target: Path) -> tuple[bytes, str]:
            try:
                artifact = converter.convert_path(target, "epub_md")
            except (RuntimeError, ValueError) as exc:
                raise epub_error(exc) from exc
            return Path(artifact.path).read_bytes(), "text/markdown; charset=utf-8"

        return {"office-pdf": office_pdf, ".epub": epub}

    def icloud_self_check(self) -> dict[str, Any]:
        """Report process (unchanged) and download-thread (expected on) materialization policies."""
        report = self._fetcher.self_check()
        _LOG.info("iCloud placeholders: process policy %s (unchanged), download thread %s (expected %s)",
                  report["process_policy"], report["thread_policy"], report["expected_thread_policy"])
        return report

    def run_maintenance(self, config: WorkspaceConfig) -> dict[str, int]:
        """Delete translations of vanished documents, VACUUM after eviction, and cap the TeX build tree."""
        root = Path(os.path.realpath(config.docs_root))

        def exists(scope: str) -> bool:
            if scope.startswith("abs:"):
                path = Path(scope[4:])
            elif scope.startswith("/"):
                path = Path(scope)
            else:
                path = root / scope
            try:
                os.stat(path)
            except OSError:
                return False
            return True

        swept = self._cache.sweep_missing_sources(exists)
        vacuumed = int(self._cache.vacuum_if_needed())
        tex = texbuild_cache_sweep(config.cache_dir)
        return {"translation_sources_removed": swept, "vacuumed": vacuumed, "texbuild_removed": tex}

    def background_jobs(self, config: WorkspaceConfig | None = None) -> list[Any]:
        """Jobs for mpworkspace.background: iCloud self-check once, translation/TeX maintenance every 6 hours.

        Without an explicit config the one passed to routes() is used.
        """
        from mpworkspace.background import BackgroundJob

        config = config if config is not None else self._mounted
        jobs = [BackgroundJob("documents-icloud-selfcheck", self.icloud_self_check, timeout_s=10.0)]
        if config is not None:
            jobs.append(BackgroundJob("documents-maintenance", lambda: self.run_maintenance(config),
                                      interval_s=6 * 3600.0, initial_delay_s=120.0, timeout_s=1800.0))
        return jobs

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return authenticated Tornado routes subclassing context.base_handler."""
        config = context.config
        self._mounted = config
        docs_root = Path(os.path.realpath(config.docs_root))
        converter, figures, tex_builder, preview = self.components(config)
        cache = self._cache
        settings = self._settings
        runner = self._runner
        heavy = self._heavy
        fetcher = self._fetcher
        export_store = self._export_store
        raw_tokens = self._raw_tokens or RawViewTokenStore(config.cookie_secret.encode("utf-8"))
        hook_roots = self._icloud_roots if self._icloud_roots is not None else tuple(default_hook_roots(docs_root))
        paster = self._paster or ClipboardImagePaster(config.cache_dir, helper=settings.paste_helper,
                                                      swiftc=settings.swiftc, runner=runner)
        writer_override = self._terminal_writer
        bundle = self
        sems: dict[str, asyncio.Semaphore] = {}
        sem_loop: list[asyncio.AbstractEventLoop | None] = [None]
        helper_path = Path(settings.frame_helper) if settings.frame_helper else (
            config.static_dir / "framehelper.js" if config.static_dir is not None else None)

        def sem(name: str) -> asyncio.Semaphore:
            loop = asyncio.get_running_loop()
            if sem_loop[0] is not loop:
                sem_loop[0] = loop
                sems.clear()
                sems.update(figvec=asyncio.Semaphore(2), pagesvg=asyncio.Semaphore(3), tex=asyncio.Semaphore(1),
                            view=asyncio.Semaphore(2))
            return sems[name]

        async def run_heavy(fn: Callable[..., Any], *args: Any, deadline: float = 130.0, **kwargs: Any) -> Any:
            return await heavy.submit(functools.partial(fn, *args, **kwargs), timeout=deadline)

        def preview_error(exc: PreviewError) -> _ApiError:
            if exc.status == 409:
                return _ApiError(409, {"error": "changed"})
            return _ApiError(exc.status, {"error": "bad_request" if exc.status == 400 else "convert",
                                          "detail": exc.reason})

        class _Handler(context.base_handler):
            def _finish_json(self, status: int, payload: dict[str, Any]) -> None:
                self.set_status(status)
                self.finish(payload)

            def _payload(self) -> dict[str, Any]:
                try:
                    data = json.loads(bytes(self._body) or b"{}")
                except ValueError:
                    raise _ApiError(400, {"error": "bad_request", "detail": "invalid json"}) from None
                if not isinstance(data, dict):
                    raise _ApiError(400, {"error": "bad_request"})
                return data

        async def _guarded(fn: Callable[..., Any], h: _Handler) -> None:
            try:
                await fn(h)
            except _ApiError as exc:
                h._finish_json(*exc.args)
            except LiveOpError as exc:
                payload = {"error": exc.code}
                if exc.detail:
                    payload["detail"] = exc.detail
                h._finish_json(exc.status_code, payload)

        async def _get_cache(h: _Handler) -> None:
            raw, src = h.get_query_argument("keys", None), h.get_query_argument("src", None)
            if raw is None:
                single = h.get_query_argument("key", None)
                keys = [single] if single is not None else None
            else:
                try:
                    keys = json.loads(raw)
                except ValueError:
                    keys = None
            if not isinstance(keys, list) or len(keys) > MAX_GET_KEYS or not src:
                raise _ApiError(400, {"error": "bad_request", "detail": "need keys and src"})
            await _cache_hits(h, src, keys, fallback_any_scope=False)

        async def _cache_hits(h: _Handler, src: str, keys: list[Any], *, fallback_any_scope: bool) -> None:
            try:
                hits = await h._run(lambda: cache.get_many(src, keys, fallback_any_scope=fallback_any_scope))
            except ValueError:
                raise _ApiError(400, {"error": "bad_request", "detail": "src"}) from None
            h.finish({"hits": hits})

        async def _post_cache(h: _Handler) -> None:
            payload = h._payload()
            if isinstance(payload.get("get"), list):
                raw_src = payload.get("src")
                if raw_src is not None and not isinstance(raw_src, str):
                    raise _ApiError(400, {"error": "bad_request", "detail": "src"})
                src = raw_src or ""
                keys = [k for k in payload["get"][:MAX_GET_KEYS] if isinstance(k, str)]
                await _cache_hits(h, src, keys, fallback_any_scope=(src == ""))
            elif "put" in payload:
                items = payload.get("put")
                if not isinstance(items, list) or not items:
                    raise _ApiError(400, {"error": "bad_request"})
                rows = [
                    (
                        item["src"] if isinstance(item.get("src"), str) else "",
                        item.get("k"),
                        json.dumps(item["v"], separators=(",", ":")) if isinstance(item.get("v"), dict) else item.get("v"),
                    )
                    for item in items[:MAX_PUT_ITEMS] if isinstance(item, dict)
                ]
                _, written = await h._run(lambda: cache.put_many(rows, allow_empty_scope=True))
                h.finish({"ok": True, "n": written, "stored": written})
            elif "replace" in payload:
                body = payload.get("replace")
                if not isinstance(body, dict):
                    raise _ApiError(400, {"error": "bad_request"})
                src, key, expected = body.get("src"), body.get("k"), body.get("expected")
                value = body.get("v")
                if isinstance(value, dict):
                    value = json.dumps(value, separators=(",", ":"))
                if ((src is not None and not isinstance(src, str)) or not isinstance(key, str) or not key
                        or not isinstance(expected, str) or (value is not None and not isinstance(value, str))):
                    raise _ApiError(400, {"error": "bad_request"})
                try:
                    replaced = await h._run(
                        lambda: cache.replace(src or "", key, value, expected=expected, allow_empty_scope=True),
                    )
                except ValueError:
                    raise _ApiError(400, {"error": "bad_request", "detail": "src"}) from None
                h.finish({"ok": True, "replaced": replaced})
            elif "reconcile" in payload or payload.get("action") == "reconcile":
                body = payload.get("reconcile") if "reconcile" in payload else payload
                if not isinstance(body, dict):
                    raise _ApiError(400, {"error": "bad_request"})
                src, keys = body.get("src"), body.get("keys")
                gen = body.get("source_gen", body.get("expected_generation"))
                if (not isinstance(src, str) or not src or not isinstance(keys, list) or len(keys) > MAX_PURGE_KEYS
                        or (gen is not None and (type(gen) is not int or gen < 0))):
                    raise _ApiError(400, {"error": "bad_request"})
                if not [k for k in keys if isinstance(k, str) and k]:
                    h.finish({"ok": False, "skipped": "empty"})
                    return
                try:
                    deleted = await h._run(lambda: cache.reconcile(src, keys, expected_generation=gen))
                except ValueError:
                    raise _ApiError(400, {"error": "bad_request", "detail": "src"}) from None
                h.finish({"ok": True, "dropped": deleted, "deleted": deleted})
            elif "purge" in payload or payload.get("action") == "purge":
                body = payload.get("purge") if "purge" in payload else payload
                if not isinstance(body, dict):
                    raise _ApiError(400, {"error": "bad_request"})
                src, keys = body.get("src"), body.get("keys") or []
                if not isinstance(src, str) or not src or not isinstance(keys, list) or len(keys) > MAX_PURGE_KEYS:
                    raise _ApiError(400, {"error": "bad_request"})
                try:
                    deleted = await h._run(lambda: cache.purge(src, keys))
                except ValueError:
                    raise _ApiError(400, {"error": "bad_request", "detail": "src"}) from None
                h.finish({"ok": True, "dropped": deleted, "deleted": deleted})
            elif payload.get("action") == "put":
                if set(payload) - {"action", "key", "envelope", "src"}:
                    raise _ApiError(400, {"error": "bad_request"})
                env = payload.get("envelope")
                if isinstance(env, dict):
                    env = json.dumps(env, separators=(",", ":"))
                _, written = await h._run(cache.put_many, [(payload.get("src") or "", payload.get("key"), env)])
                h.finish({"stored": bool(written)})
            else:
                raise _ApiError(400, {"error": "bad_request", "detail": "need get|put"})

        async def _get_source_gen(h: _Handler) -> None:
            src = h.get_query_argument("src")
            try:
                generation = await h._run(cache.source_generation, src)
            except ValueError:
                raise web.HTTPError(400) from None
            h.finish({"src": src, "generation": generation})

        async def _post_translate(h: _Handler) -> None:
            status, body = await bundle.translate_client.translate(h._payload())
            h._finish_json(status, body)

        async def _post_figbox(h: _Handler) -> None:
            payload = h._payload()
            try:
                source = await run_heavy(preview.pdf_source, payload.get("path"))
            except PreviewError as exc:
                raise preview_error(exc) from None
            root = source.figure_cache.root
            try:
                result = await run_heavy(extract_pdf_figboxes, root, source.source, runner=runner, deadline=35.0)
            except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
                _LOG.warning("figbox failed: %s", exc)
                result = {"ok": False, "why": "error", "boxes": []}
            h.finish(result)

        async def _post_figvec(h: _Handler) -> None:
            payload = h._payload()
            if isinstance(payload.get("reject"), str):
                box = payload.get("box") if isinstance(payload.get("box"), dict) else {}
                _LOG.info("figvec skip p%s box=%s %s", payload.get("page"), box, payload["reject"][:70])
                h.set_status(204)
                h.finish()
                return
            try:
                source = await run_heavy(preview.pdf_source, payload.get("path"))
            except PreviewError as exc:
                raise preview_error(exc) from None
            try:
                page = int(payload.get("page"))
                box = payload.get("box") or {}
                left, top = float(box["left"]), float(box["top"])
                width, height = float(box["width"]), float(box["height"])
            except (TypeError, ValueError, KeyError):
                raise _ApiError(400, {"error": "bad_request", "detail": "box"}) from None
            if page < 1 or width <= 0 or height <= 0:
                raise _ApiError(400, {"error": "bad_request", "detail": "range"})
            async with sem("figvec"):
                try:
                    result, hit = await run_heavy(build_figvec, source.figure_cache, source.source, page, left,
                                                  top, width, height, runner=runner, deadline=60.0)
                except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                    _LOG.warning("figvec failed: %s", exc)
                    result, hit = {"ok": False, "why": "error"}, False
            h.set_header("X-Figvec-Cache", "hit" if hit else "miss")
            if not result.get("ok"):
                h.set_status(204)
                h.set_header("X-Figvec-Why", str(result.get("why", "no")))
                h.finish()
                return
            h.set_header("Content-Type", "image/svg+xml; charset=utf-8")
            h.set_header("Content-Encoding", "gzip")
            h.set_header("Content-Security-Policy", _SVG_SANDBOX_CSP)
            h.set_header("X-Content-Type-Options", "nosniff")
            h.finish(result["gz"])

        async def _get_pagesvg(h: _Handler) -> None:
            rel = h.get_query_argument("path", "")
            raw_abs = h.get_query_argument("abs", "")
            want = h.get_query_argument("ver", "")
            try:
                if raw_abs:
                    files = h.settings.get("workspace_files")
                    resolve = getattr(files, "resolve_delivery_target", None)
                    target = await h._run(resolve, "", raw_abs, h.request.headers.get("Sec-Fetch-Site")) \
                        if callable(resolve) else None
                    if target is None or target.suffix.lower() != ".pdf":
                        raise _ApiError(400, {"error": "bad_request", "detail": "path"})
                    await run_heavy(preview.ensure_local, target)
                    if want and _version(target) != want:
                        raise _ApiError(409, {"error": "changed"})
                    source = PdfSource(FigureCache(target.parent, config.cache_dir, runner=runner), target.name, target)
                else:
                    source = await run_heavy(preview.pdf_source, rel, want)
            except PreviewError as exc:
                raise preview_error(exc) from None
            try:
                page = int(h.get_query_argument("page", ""))
            except ValueError:
                raise _ApiError(400, {"error": "bad_request", "detail": "page"}) from None
            if page < 1:
                raise _ApiError(400, {"error": "bad_request", "detail": "range"})
            async with sem("pagesvg"):
                try:
                    gz, hit = await run_heavy(page_svg, source.figure_cache, source.source, page, runner=runner,
                                              deadline=60.0)
                except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
                    _LOG.warning("page SVG failed: %s", exc)
                    gz, hit = None, False
            if want and await h._run(lambda: _version(source.original) != want):
                raise _ApiError(409, {"error": "changed"})
            if gz is None:
                h.set_status(404)
                h.finish()
                return
            h.set_header("Content-Type", "image/svg+xml; charset=utf-8")
            h.set_header("Content-Encoding", "gzip")
            h.set_header("Content-Security-Policy", _SVG_SANDBOX_CSP)
            h.set_header("X-Content-Type-Options", "nosniff")
            h.set_header("Cache-Control", "private, max-age=600" if want else "no-store")
            h.set_header("X-Pagesvg-Cache", "hit" if hit else "miss")
            h.finish(gz)

        async def _get_furniture(h: _Handler) -> None:
            try:
                source = await run_heavy(preview.pdf_source, h.get_query_argument("path", ""))
            except PreviewError as exc:
                raise preview_error(exc) from None
            try:
                pages = int(h.get_query_argument("pages", ""))
            except ValueError:
                raise _ApiError(400, {"error": "bad_request", "detail": "pages"}) from None
            if pages < 1 or pages > MAX_PAGES:
                raise _ApiError(400, {"error": "bad_request", "detail": "range"})
            client = bundle.translate_client
            try:
                result, state = await analyze_furniture(
                    source.figure_cache, source.source, pages,
                    body_probe=client.probe_body_box, blob_probe=client.probe_blob,
                    run_blocking=run_heavy, runner=runner,
                )
            except TimeoutError:
                _LOG.warning("furniture analysis timed out for %s", source.source)
                result, state = {"box": None, "why": "timeout", "asked": 0}, "miss"
            _LOG.info("furniture box=%s why=%s asked=%s", result.get("box"), result.get("why"), result.get("asked"))
            h.set_header("X-Furniture-Cache", state)
            h.finish(result)

        async def _post_furniture_405(h: _Handler) -> None:
            h.set_status(405)
            h.set_header("Allow", "GET")
            h.finish({"error": "method_not_allowed"})

        async def _post_texbuild(h: _Handler) -> None:
            payload = h._payload()
            resolved = await h._run(preview.resolve, payload.get("path"))
            if resolved is None or resolved[0].suffix.lower() != ".tex":
                raise _ApiError(400, {"error": "bad_request", "detail": "path"})
            calls = payload.get("calls")
            calls = [c for c in calls if isinstance(c, str)] if isinstance(calls, list) else []
            await run_heavy(fetcher.ensure_local, resolved[0])
            async with sem("tex"):
                try:
                    result = await run_heavy(tex_builder.build, resolved[1], calls=calls, deadline=200.0)
                except ValueError:
                    raise _ApiError(400, {"error": "bad_request", "detail": "path"}) from None
                except TimeoutError:
                    result = {"ok": False, "why": "timeout", "engine": None, "rc": None, "errors": 0}
            h.finish(result)

        async def _post_view(h: _Handler) -> None:
            payload = h._payload()
            source: Path | None = None

            def ensure_local(path: Path) -> None:
                nonlocal source
                preview.ensure_local(path)
                source = path

            async with sem("view"):
                try:
                    issued = await run_heavy(raw_tokens.issue_view, docs_root, payload.get("path"),
                                             converter=converter, ensure_local=ensure_local, deadline=70.0)
                except PreviewError as exc:
                    raise _ApiError(exc.status, {"error": "icloud", "detail": exc.reason}) from None
                except (RuntimeError, TimeoutError) as exc:
                    raise _ApiError(502, {"error": "convert", "detail": str(exc)}) from None
            files = h.settings.get("workspace_files")
            if files is not None and source is not None:
                files.bypass_stat_cache(source)
            h.set_header("X-Doc-Ver", issued["ver"])
            h.set_header("X-Doc-Meta", issued["meta"])
            h.finish(issued)

        async def _post_export_zip(h: _Handler) -> None:
            payload = h._payload()
            token = await run_heavy(export_store.create, payload.get("files"),
                                    name=str(payload.get("name") or "translated"), deadline=60.0)
            h.finish({"ok": True, "url": f"/api/export/get?t={token}"})

        class _RawHandler(_Handler):
            async def prepare(self) -> None:
                if self.request.method not in ("GET", "HEAD"):
                    self.set_header("Allow", "GET, HEAD")
                    raise web.HTTPError(405)
                # The signed token in the path is the credential: sandboxed opaque-origin frames cannot send
                # SameSite cookies with their subresource requests.
                self._prepare_body_buffer()

            async def _serve(self, token: str, req_path: str, *, include_body: bool) -> None:
                try:
                    data, content_type, is_entry = await run_heavy(
                        raw_tokens.resolve_raw_asset, docs_root, token, req_path, converter=converter,
                        ensure_local=preview.ensure_local, deadline=70.0)
                except PreviewError as exc:
                    self.set_status(exc.status)
                    self.finish(exc.reason)
                    return
                except LiveOpError as exc:
                    self.set_status(exc.status_code)
                    self.finish("forbidden\n" if exc.status_code == 403 else exc.detail)
                    return
                except (RuntimeError, TimeoutError) as exc:
                    self.set_status(502)
                    self.finish(str(exc))
                    return
                ext = Path(req_path).suffix.lower()
                csp = RAW_SANDBOX_CSP
                if is_entry:
                    port = settings.frame_port if settings.frame_port is not None else getattr(config, "public_port", None)
                    raw_host = f"{self.request.host_name}:{port}" if port is not None else self.request.host
                    ingress = self.settings.get("workspace_ingress")
                    trusted = {
                        o for o in (
                            _normalize_origin(x)
                            for x in (*(getattr(ingress, "allowed_origins", ()) or ()), *(config.allowed_origins or ()))
                        )
                        if o is not None
                    }
                    ancestors = ["'self'"]
                    if raw_host and not any(ch.isspace() or ch in ";," for ch in raw_host):
                        http_o = _normalize_origin(f"http://{raw_host}")
                        https_o = _normalize_origin(f"https://{raw_host}")
                        is_loopback = self.request.host_name in ("127.0.0.1", "localhost", "::1", "[::1]")
                        if (http_o and http_o in trusted) or (https_o and https_o in trusted) or (
                            is_loopback and port is not None
                        ):
                            if http_o:
                                ancestors.append(http_o)
                            if https_o:
                                ancestors.append(https_o)
                    csp += "; frame-ancestors " + " ".join(ancestors)
                    if content_type.startswith("text/html"):
                        data = await self._run(_inject_helper, data, helper_path)
                self.set_header("Content-Type", content_type)
                self.set_header("Content-Security-Policy", csp)
                self.set_header("Referrer-Policy", "no-referrer")
                self.set_header("X-Content-Type-Options", "nosniff")
                self.set_header("Cache-Control", "no-store" if is_entry else "private, max-age=300")
                if ext in RAW_CORS_EXTS:
                    self.set_header("Access-Control-Allow-Origin", "null")
                self.set_header("Content-Length", str(len(data)))
                if include_body:
                    self.write(data)
                self.finish()

            async def get(self, token: str, req_path: str) -> None:
                await self._serve(token, req_path, include_body=True)

            async def head(self, token: str, req_path: str) -> None:
                await self._serve(token, req_path, include_body=False)

        class _ExportGetHandler(_Handler):
            async def get(self) -> None:
                item = export_store.pop(self.get_query_argument("t", ""))
                if item is None:
                    self.set_status(404)
                    self.set_header("Content-Type", "text/plain; charset=utf-8")
                    self.finish(message("export.expired"))
                    return
                filename, blob = item
                self.set_header("Content-Type", "application/zip")
                self.set_header("Content-Length", str(len(blob)))
                self.set_header("Content-Disposition", _attachment_header(filename))
                self.finish(blob)

        class _PasteImageHandler(_Handler):
            _body_limit = _PASTE_BODY_LIMIT

            def _writer(self) -> Callable[[str], Any] | None:
                if writer_override is not None:
                    return writer_override
                session_for = getattr(self.settings.get("workspace_terminal"), "session_for", None)
                if callable(session_for):
                    session = session_for("main")
                    if session is not None and getattr(session, "is_alive", lambda: False)():
                        return session.write_input
                return None

            async def post(self) -> None:
                raw = bytes(self._body)
                writer = self._writer()
                try:
                    validate_paste(raw, terminal_alive=writer is not None)
                    parked: ParkedImage = await run_heavy(paster.park, raw, deadline=60.0)
                except LiveOpError as exc:
                    self._finish_json(exc.status_code, {"ok": False, "error": exc.code if not exc.detail
                                                        else exc.detail})
                    return
                except TimeoutError:
                    self._finish_json(500, {"ok": False, "error": message("paste.park_failed", line="timeout")})
                    return
                try:
                    assert writer is not None
                    writer("\x16")
                except Exception as exc:  # noqa: BLE001 - any terminal write failure aborts the paste visibly
                    try:
                        await run_heavy(parked.abort, deadline=10.0)
                    except TimeoutError:
                        pass
                    self._finish_json(500, {"ok": False, "error": message("paste.ctrl_v_failed", error=exc)[:120]})
                    return
                try:
                    event = await run_heavy(parked.wait, deadline=40.0)
                except TimeoutError:
                    try:
                        await run_heavy(parked.abort, deadline=10.0)
                    except TimeoutError:
                        pass
                    event = "TIMEOUT"
                self.finish({"ok": event != "TIMEOUT", "event": event,
                             "detail": message("paste.delivered" if event != "TIMEOUT" else "paste.not_read")})

        class _ICloudHookHandler(_Handler):
            _body_limit = 256 * 1024

            async def prepare(self) -> None:
                if not check_loopback_hook_request(self.request.remote_ip, self.request.headers,
                                                   serve_entrance=bool(self.settings.get("serve_entrance"))):
                    self.set_status(403)
                    self.finish({"ok": False, "error": "host_gate_closed"})
                    return
                if self.request.method != "POST":
                    self.set_header("Allow", "POST")
                    raise web.HTTPError(405)
                # A verified direct loopback CLI hook (strict Host, no proxy or browser headers) needs no cookie.
                self._prepare_body_buffer()

            async def post(self) -> None:
                try:
                    payload = json.loads(bytes(self._body) or b"{}")
                except ValueError:
                    self.finish({})
                    return
                try:
                    result = await run_heavy(handle_pretooluse_hook, payload, roots=hook_roots, fetcher=fetcher,
                                             timeout=_HOOK_TIMEOUT_S, deadline=_HOOK_TIMEOUT_S + 3)
                except TimeoutError:
                    result = _hook_timeout_output(payload)
                self.finish(result)

        callbacks = (
            (r"/api/tr/cache/?", "_CacheHandler", _get_cache, _post_cache, None),
            (r"/api/tr/source-gen/?", "_SourceGenHandler", _get_source_gen, None, None),
            (r"/api/translate/?", "_TranslateHandler", None, _post_translate, None),
            (r"/api/figbox/?", "_FigBoxHandler", None, _post_figbox, None),
            (r"/api/figvec/?", "_FigVecHandler", None, _post_figvec, None),
            (r"/api/pagesvg/?", "_PageSvgHandler", _get_pagesvg, None, None),
            (r"/api/furniture/?", "_FurnitureHandler", _get_furniture, _post_furniture_405, None),
            (r"/api/texbuild/?", "_TexBuildHandler", None, _post_texbuild, None),
            (r"/api/view/?", "_ViewHandler", None, _post_view, None),
            (r"/api/export/zip/?", "_ExportZipHandler", None, _post_export_zip, _ZIP_BODY_LIMIT),
        )
        return (
            *((path, context.route_factory(
                _Handler, name=name, body_limit=limit,
                get=functools.partial(_guarded, get) if get is not None else None,
                post=functools.partial(_guarded, post) if post is not None else None,
            )) for path, name, get, post, limit in callbacks),
            (r"/api/raw/([^/]+)/(.*)", _RawHandler),
            (r"/api/export/get/?", _ExportGetHandler),
            (r"/api/paste/image/?", _PasteImageHandler),
            (r"/api/icloud/hook/?", _ICloudHookHandler),
        )

    def close(self) -> None:
        """Release the translation cache, the heavy work pool, and the iCloud pools owned by this bundle."""
        if self._owns_cache:
            self._cache.close()
        if self._owns_heavy:
            self._heavy.shutdown()
        if self._owns_fetcher:
            self._fetcher.close()


def _hook_timeout_output(payload: Any) -> dict[str, Any]:
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    raw = str(tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
              or (payload.get("cwd") if isinstance(payload, dict) else "") or "")
    context = format_hook_context({"error": message("icloud.download_timeout", seconds=_HOOK_TIMEOUT_S)}, raw)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}}


def _version(path: Path) -> str:
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return f"{st.st_mtime_ns}-{st.st_size}"


def _inject_helper(html: bytes, helper: Path | None) -> bytes:
    """Inline the isolated-view frame helper script before </head> (else before <body>, else appended)."""
    if helper is None:
        return html
    try:
        script = helper.read_bytes()
    except OSError as exc:
        _LOG.warning("frame helper unavailable: %s", exc)
        return html
    tag = b"<script>" + script + b"</script>"
    head = html.find(b"</head>")
    if head >= 0:
        return html[:head] + tag + html[head:]
    body = html.find(b"<body")
    if body >= 0:
        return html[:body] + tag + html[body:]
    return html + tag
