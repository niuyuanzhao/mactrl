"""Tornado composition root for the authenticated workspace core."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError, version
import logging
from tornado import httputil, routing, web

from mpcore.cache import WorkPool
from mpcore.credentials import CredentialBroker
from mpcore.http_guard import IngressPolicy, check_safe_next_url
from mpworkspace.auth import SessionAuth, render_login_html
from mpworkspace.bundles import BundleContext, OptionalBundle, validate_bundle_routes
from mpworkspace.config import WorkspaceConfig
from mpworkspace.file_routes import file_routes
from mpworkspace.files import FileService
from mpworkspace.handler_base import BaseHandler, json_route
from mpworkspace.proxy import CodeOwnerService, SafeGZipContentEncoding
from mpworkspace.proxy.app import create_proxy_http_client
from mpworkspace.proxy.code_owner import cancel_owner_long_poll, serve_owner_long_poll
from mpworkspace.proxy.handlers import WS_MAX_MESSAGE_BYTES, _AppHttpProxyHandler, _AppWsProxyHandler, _PathWsUpgradeMatcher
from mpworkspace.proxy.settings import load_subport_settings
from mpworkspace.reading import ReadingService
from mpworkspace.reading_handlers import reading_http_routes
from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET
from mpworkspace.site_routes import StaticAssets, site_routes
from mpworkspace.terminal import TerminalService
from mpworkspace.terminal_routes import terminal_routes
from mpworkspace.terminal_ws import TerminalSocketHandler
from mpworkspace.tmux_ops import TmuxWorkspaceOps
from mpworkspace.ui_control import UiControl, ui_control_routes
from mpworkspace.ui_prefs import UiPrefsConflictError, UiPrefsStore
from mpworkspace.ui_text import ui_text
from mpworkspace.web_apps import WebAppsRegistry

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
        if not password or not await auth.verify_password_paced(password):
            self.set_status(401)
            self._render(target, ui_text("auth.login.wrong_password"))
            return
        auth.set_session_cookie(self)
        self.redirect(target)


class _LogoutHandler(BaseHandler):
    """Clear the session and mark this browser signed out so bypass entrances stop applying."""

    _navigation = False

    def _sign_out(self) -> None:
        self.settings["workspace_auth"].sign_out(self)
        self.redirect("/login")

    def get(self) -> None:
        self._sign_out()

    def post(self) -> None:
        self._sign_out()


async def _get_capabilities(h: BaseHandler) -> dict:
    store: UiPrefsStore = h.settings["workspace_ui_prefs"]
    ui_prefs, ui_prefs_rev = await h._run(store.load)
    return {
        "bundles": sorted(h.settings["workspace_bundles"].keys()),
        "version": h.settings["workspace_version"],
        "ui_prefs": ui_prefs,
        "ui_prefs_rev": ui_prefs_rev,
    }


async def _get_ui_prefs(h: BaseHandler) -> dict:
    store: UiPrefsStore = h.settings["workspace_ui_prefs"]
    prefs, rev = await h._run(store.load)
    return {"prefs": prefs, "rev": rev, "file": store.file_label}


async def _post_ui_prefs(h: BaseHandler) -> tuple[int, dict]:
    store: UiPrefsStore = h.settings["workspace_ui_prefs"]
    try:
        payload = h._json()
    except web.HTTPError:
        return 400, {"error": "Request body must be valid JSON."}
    if not isinstance(payload, dict):
        return 400, {"error": "Request body must be a JSON object."}
    if "prefs" not in payload:
        return 400, {"error": "Missing required 'prefs' field."}
    expected_rev = payload.get("expected_rev")
    if expected_rev is not None and not isinstance(expected_rev, str):
        return 400, {"error": "expected_rev must be a string or null."}
    raw_prefs = payload["prefs"]

    def _save() -> tuple[dict | None, str | None, str | None]:
        try:
            saved, new_rev = store.save(raw_prefs, expected_rev=expected_rev)
        except ValueError as exc:
            return None, None, str(exc)
        return saved, new_rev, None

    try:
        prefs, rev, err = await h._run(_save)
    except UiPrefsConflictError as exc:
        return 409, {
            "error": "UI preferences changed concurrently.",
            "prefs": exc.prefs, "rev": exc.rev, "file": store.file_label,
        }
    if err is not None:
        return 400, {"error": err}
    return 200, {"ok": True, "prefs": prefs, "rev": rev, "file": store.file_label}


_CapabilitiesHandler = json_route(BaseHandler, get=_get_capabilities, name="_CapabilitiesHandler")
_UiPrefsHandler = json_route(
    BaseHandler, get=_get_ui_prefs, post=_post_ui_prefs, body_limit=64 * 1024, name="_UiPrefsHandler",
)


class _CodeOwnerHandler(BaseHandler):
    """Parent-page owner query for the code layer; with ``inst`` it long-polls unless ``now=1``."""

    _wait_task: asyncio.Future | None = None

    async def get(self) -> None:
        reply = await serve_owner_long_poll(self, self.settings["workspace_code_owner"])
        if reply is not None:
            self.write(reply)

    def on_connection_close(self) -> None:
        cancel_owner_long_poll(self)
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
    serve_offset: int = DEFAULT_SERVE_OFFSET,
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
    web_apps = WebAppsRegistry(config.resolved_web_apps_path(), base_port=config.public_port, serve_offset=serve_offset)
    resolved_reading = reading_service if reading_service is not None else ReadingService(config)
    work_pool = WorkPool(max_workers=8, queue_capacity=64)
    ui_control = UiControl(
        resolved_reading, config.docs_root, lambda index: work_pool.submit(resolved_tmux_ops.select_window, index, timeout=5.0),
    )
    routes: list[tuple | routing.Rule] = [
        routing.Rule(_PathWsUpgradeMatcher(), _AppWsProxyHandler),
        (r"/apps/([a-z0-9][a-z0-9_-]*)(?:/(.*))?", _AppHttpProxyHandler),
        (r"/login/?", _LoginHandler),
        (r"/logout/?", _LogoutHandler),
        (r"/api/capabilities/?", _CapabilitiesHandler),
        (r"/api/ui/prefs/?", _UiPrefsHandler),
        *site_routes(static_reader is not None),
        *file_routes(),
        *reading_http_routes(),
        *ui_control_routes(ui_control),
        *terminal_routes(),
        (r"/api/code/owner/?", _CodeOwnerHandler),
    ]
    mounted_bundles: dict[str, OptionalBundle] = {}
    claimed_patterns: set[str] = set()
    context = BundleContext(config=config, base_handler=BaseHandler)
    try:
        web_apps.reload_if_changed()
        proxy_settings = load_subport_settings(config)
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
            workspace_web_apps=web_apps,
            workspace_app_proxy_settings=proxy_settings,
            workspace_app_broker=CredentialBroker(),
            websocket_max_message_size=WS_MAX_MESSAGE_BYTES,
            workspace_terminal=resolved_terminal,
            workspace_reading=resolved_reading,
            workspace_ui=ui_control,
            workspace_files=file_service if file_service is not None else _file_service(config, bundles),
            workspace_tmux_ops=resolved_tmux_ops,
            workspace_code_owner=resolved_code_owner,
            workspace_pool=work_pool,
            workspace_bg_pool=WorkPool(max_workers=4, queue_capacity=32),
            workspace_sockets={},
            workspace_bundles=mounted_bundles,
            workspace_static=static_reader,
            workspace_ui_prefs=ui_prefs_store,
            workspace_version=release,
            workspace_routes=list(routes),
        )
        add_listener = getattr(mounted_bundles.get("notifications"), "add_event_listener", None)
        invalidate = getattr(resolved_tmux_ops, "invalidate_windows_watch", None)
        notify = getattr(resolved_tmux_ops, "_notify_windows_changed", None)
        if callable(add_listener) and callable(invalidate):
            bg_pool = app.settings["workspace_bg_pool"]
            add_listener(lambda: invalidate(bg_pool))
        elif callable(add_listener) and callable(notify):
            bg_pool = app.settings["workspace_bg_pool"]
            add_listener(lambda: asyncio.create_task(bg_pool.submit(notify, timeout=5.0)))
        app.settings["workspace_app_proxy_client"] = create_proxy_http_client(proxy_settings, stateless=True)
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
