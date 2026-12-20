"""Tornado composition root for the authenticated workspace core."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError, version
import logging

from tornado import httputil, web

from mpcore.cache import WorkPool
from mpcore.http_guard import IngressPolicy, check_safe_next_url
from mpworkspace.auth import SessionAuth, render_login_html
from mpworkspace.bundles import BundleContext, OptionalBundle, validate_bundle_routes
from mpworkspace.config import WorkspaceConfig
from mpworkspace.file_routes import file_routes
from mpworkspace.files import FileService
from mpworkspace.handler_base import BaseHandler
from mpworkspace.proxy import CodeOwnerService, SafeGZipContentEncoding, owner_query
from mpworkspace.reading import ReadingService
from mpworkspace.reading_handlers import reading_http_routes
from mpworkspace.site_routes import StaticAssets, site_routes
from mpworkspace.terminal import TerminalService
from mpworkspace.terminal_routes import terminal_routes
from mpworkspace.terminal_ws import TerminalSocketHandler
from mpworkspace.tmux_ops import TmuxWorkspaceOps
from mpworkspace.ui_prefs import UiPrefsConflictError, UiPrefsStore
from mpworkspace.ui_text import ui_text

_LOG = logging.getLogger(__name__)

__all__ = ["BaseHandler", "TerminalSocketHandler", "close_workspace_app", "create_workspace_app"]

class _LoginHandler(BaseHandler):
    """Self-contained password form; a successful POST issues the session cookie and navigates away."""

    _navigation = True
    _public = True
    _body_limit = 16 * 1024

    def _render(self, target: str, error: str | None = None) -> None:
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        self.write(render_login_html(target, error=error))

    def get(self) -> None:
        target = check_safe_next_url(self.get_query_argument("next", "/"))
        if self.settings["workspace_auth"].identify(self):
            self.redirect(target)
            return
        self._render(target)

    async def post(self) -> None:
        if self.request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
            raise web.HTTPError(415)
        fields: dict[str, list[bytes]] = {}
        try:
            httputil.parse_body_arguments(
                "application/x-www-form-urlencoded", bytes(self._body), fields, {}, self.request.headers,
            )
        except httputil.HTTPInputError:
            raise web.HTTPError(400) from None
        target = check_safe_next_url(self.decode_argument(fields.get("next", [b"/"])[-1], "next"))
        password = self.decode_argument(fields.get("password", [b""])[-1], "password")
        auth = self.settings["workspace_auth"]
        if not password or not await self._run(auth.verify_password, password):
            await auth.delay_failure()
            self.set_status(401)
            self._render(target, ui_text("auth.login.wrong_password"))
            return
        auth.set_session_cookie(self)
        self.redirect(target)


class _LogoutHandler(BaseHandler):
    """Clear the session and mark this browser signed out so bypass entrances stop applying."""

    _navigation = True

    def _sign_out(self) -> None:
        self.settings["workspace_auth"].sign_out(self)
        self.redirect("/login")

    def get(self) -> None:
        self._sign_out()

    def post(self) -> None:
        self._sign_out()


class _CapabilitiesHandler(BaseHandler):
    async def get(self) -> None:
        bundles = sorted(self.settings["workspace_bundles"].keys())
        store: UiPrefsStore = self.settings["workspace_ui_prefs"]
        ui_prefs, ui_prefs_rev = await self._run(store.load)
        self.write({
            "bundles": bundles,
            "version": self.settings["workspace_version"],
            "ui_prefs": ui_prefs,
            "ui_prefs_rev": ui_prefs_rev,
        })


class _UiPrefsHandler(BaseHandler):
    """Read and atomically update persisted workspace UI layout preferences."""

    _body_limit = 64 * 1024

    async def get(self) -> None:
        store: UiPrefsStore = self.settings["workspace_ui_prefs"]
        prefs, rev = await self._run(store.load)
        self.set_header("Cache-Control", "no-store")
        self.write({"prefs": prefs, "rev": rev, "file": store.file_label})

    async def post(self) -> None:
        store: UiPrefsStore = self.settings["workspace_ui_prefs"]
        try:
            payload = self._json()
        except web.HTTPError:
            self.set_status(400)
            self.write({"error": "Request body must be valid JSON."})
            return
        if not isinstance(payload, dict):
            self.set_status(400)
            self.write({"error": "Request body must be a JSON object."})
            return
        if "prefs" not in payload:
            self.set_status(400)
            self.write({"error": "Missing required 'prefs' field."})
            return
        expected_rev = payload.get("expected_rev")
        if expected_rev is not None and not isinstance(expected_rev, str):
            self.set_status(400)
            self.write({"error": "expected_rev must be a string or null."})
            return

        raw_prefs = payload["prefs"]

        def _save() -> tuple[dict | None, str | None, str | None]:
            try:
                saved, new_rev = store.save(raw_prefs, expected_rev=expected_rev)
            except ValueError as exc:
                return None, None, str(exc)
            return saved, new_rev, None

        try:
            prefs, rev, err = await self._run(_save)
        except UiPrefsConflictError as exc:
            self.set_status(409)
            self.write({
                "error": "UI preferences changed concurrently.",
                "prefs": exc.prefs,
                "rev": exc.rev,
                "file": store.file_label,
            })
            return
        if err is not None:
            self.set_status(400)
            self.write({"error": err})
            return
        self.write({"ok": True, "prefs": prefs, "rev": rev, "file": store.file_label})


class _CodeOwnerHandler(BaseHandler):
    """Parent-page owner query for the code layer; with ``inst`` it long-polls unless ``now=1``."""

    _wait_task: asyncio.Future | None = None

    async def get(self) -> None:
        code_owner: CodeOwnerService = self.settings["workspace_code_owner"]
        inst = self.get_query_argument("inst", None)
        now = self.get_query_argument("now", "") == "1"
        timeout = self.get_query_argument("timeout", None)
        try:
            self._wait_task = asyncio.ensure_future(owner_query(code_owner, inst, now=now, timeout=timeout))
            reply = await self._wait_task
        except asyncio.CancelledError:
            return
        except ValueError:
            raise web.HTTPError(400) from None
        self.write(reply)

    def on_connection_close(self) -> None:
        if self._wait_task is not None and not self._wait_task.done():
            self._wait_task.cancel()
        super().on_connection_close()


class _NotFoundHandler(BaseHandler):
    _public = True

    async def prepare(self) -> None:
        await super().prepare()
        raise web.HTTPError(404)


def _file_service(config: WorkspaceConfig, bundles: Sequence[OptionalBundle]) -> FileService:
    """FileService wired to the documents bundle's iCloud materializer and preview converters when enabled."""
    documents = next((b for b in bundles if getattr(b, "name", "") == "documents"), None)
    converters = getattr(documents, "preview_converters", None)
    return FileService(
        config,
        materializer=getattr(documents, "file_materializer", None),
        preview_converters=converters(config) if callable(converters) else None,
    )


def create_workspace_app(
    config: WorkspaceConfig,
    *,
    terminal_service=None,
    reading_service=None,
    file_service=None,
    tmux_ops: TmuxWorkspaceOps | None = None,
    code_owner: CodeOwnerService | None = None,
    bundles: Sequence[OptionalBundle] = (),
) -> web.Application:
    """Compose the core routes, mount any explicit opt-in bundles, and migrate state before serving."""
    try:
        release = version("mpworkspace")
    except PackageNotFoundError:
        release = "0.1.0"
    static_reader = StaticAssets(config.static_dir) if config.static_dir is not None else None
    resolved_terminal = terminal_service if terminal_service is not None else TerminalService(config)
    transcript_store = next((getattr(b, "store", None) for b in bundles if b.name == "transcripts"), None)
    resolved_tmux_ops = (
        tmux_ops if tmux_ops is not None else TmuxWorkspaceOps(config, resolved_terminal, transcript_store=transcript_store)
    )
    resolved_code_owner = code_owner if code_owner is not None else CodeOwnerService.for_config(config)
    ui_prefs_store = UiPrefsStore(config.resolved_ui_prefs_path())
    routes: list[tuple] = [
        (r"/login/?", _LoginHandler),
        (r"/logout/?", _LogoutHandler),
        (r"/api/capabilities/?", _CapabilitiesHandler),
        (r"/api/ui/prefs/?", _UiPrefsHandler),
        *site_routes(static_reader is not None),
        *file_routes(),
        *reading_http_routes(),
        *terminal_routes(),
        (r"/api/code/owner/?", _CodeOwnerHandler),
    ]
    mounted_bundles: dict[str, OptionalBundle] = {}
    claimed_patterns: set[str] = set()
    context = BundleContext(config=config, base_handler=BaseHandler)
    try:
        for bundle in bundles:
            if not isinstance(bundle, OptionalBundle):
                raise TypeError("Each optional bundle must satisfy the OptionalBundle protocol.")
            if bundle.name in mounted_bundles:
                raise ValueError(f"Duplicate optional bundle '{bundle.name}'.")
            routes.extend(
                validate_bundle_routes(
                    bundle.name,
                    bundle.routes(context),
                    base_handler=BaseHandler,
                    claimed_patterns=claimed_patterns,
                )
            )
            mounted_bundles[bundle.name] = bundle
        app = web.Application(
            routes,
            transforms=[SafeGZipContentEncoding],
            default_handler_class=_NotFoundHandler,
            workspace_config=config,
            workspace_ingress=IngressPolicy(allowed_origins=config.allowed_origins, allow_cross_site_navigation=True),
            workspace_auth=SessionAuth(config),
            workspace_terminal=resolved_terminal,
            workspace_reading=reading_service if reading_service is not None else ReadingService(config),
            workspace_files=file_service if file_service is not None else _file_service(config, bundles),
            workspace_tmux_ops=resolved_tmux_ops,
            workspace_code_owner=resolved_code_owner,
            workspace_pool=WorkPool(max_workers=8, queue_capacity=64),
            workspace_bg_pool=WorkPool(max_workers=2, queue_capacity=32),
            workspace_sockets={},
            workspace_bundles=mounted_bundles,
            workspace_static=static_reader,
            workspace_ui_prefs=ui_prefs_store,
            workspace_version=release,
            workspace_routes=list(routes),
        )
        add_listener = getattr(mounted_bundles.get("notifications"), "add_event_listener", None)
        refresh = getattr(resolved_tmux_ops, "_notify_windows_changed", None)
        if callable(add_listener) and callable(refresh):
            task: asyncio.Task[None] | None = None
            dirty = False

            async def refresh_windows() -> None:
                nonlocal dirty
                while dirty:
                    dirty = False
                    try:
                        await app.settings["workspace_bg_pool"].submit(refresh, timeout=5.0)
                    except Exception as exc:
                        _LOG.warning("Could not refresh tmux windows after notification ingress (%s).", type(exc).__name__)

            def on_ring_event() -> None:
                nonlocal task, dirty
                dirty = True
                if task is None or task.done():
                    task = asyncio.create_task(refresh_windows())

            add_listener(on_ring_event)
        return app
    except BaseException:
        if static_reader is not None:
            static_reader.close()
        raise


def close_workspace_app(app: web.Application) -> None:
    """Close mounted optional bundles and core services cleanly, propagating any first error."""
    first_error: BaseException | None = None
    for bundle in reversed(list(app.settings.get("workspace_bundles", {}).values())):
        try:
            bundle.close()
        except BaseException as exc:  # pragma: no cover - defensive teardown aggregation
            if first_error is None:
                first_error = exc
    for key in (
        "workspace_tmux_ops",
        "workspace_terminal",
        "workspace_reading",
        "workspace_files",
        "workspace_static",
        "workspace_pool",
        "workspace_bg_pool",
    ):
        resource = app.settings.get(key)
        if resource is not None:
            closer = getattr(resource, "close", None) or getattr(resource, "shutdown", None)
            if closer is not None:
                try:
                    closer()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
    if first_error is not None:
        raise first_error
