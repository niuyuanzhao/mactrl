"""Runnable Tornado HTTP/WS server entrypoint for the core workspace.

Listeners: the main surface on ``--host:--port``; a loopback-only Tailscale-serve entrance
(``serve_entrance``) at ``port + --serve-offset``; with ``--enable-proxies`` one sub-port
proxy per spec plus its own loopback serve entrance. ``passwd`` and ``serve-map`` are
administrative subcommands (see admin_cli).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
from importlib import import_module
import logging
import os
from pathlib import Path
import resource
import shutil
import signal
import sys
from typing import Any

from tornado import web
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcore.resource import ManifestError, ResourceSpec, SnapshotLoader
from mpworkspace.admin_cli import ADMIN_COMMANDS, run_admin
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.auth import load_or_create_cookie_secret, read_password_file
from mpworkspace.background import BackgroundJob, BackgroundLoops, core_background_jobs
from mpworkspace.bundles import OptionalBundle
from mpworkspace.config import DEFAULT_TMUX_SOCKET, WorkspaceConfig
from mpworkspace.origins import allowed_origins, refresh_server_origins
from mpworkspace.proxy import (
    CodeOwnerService,
    close_subport_proxy_app,
    start_subport_proxies,
)
from mpworkspace.pty_bridge import PtyTerminalService, build_web_terminal_commands
from mpworkspace.serve_map import DEFAULT_SERVE_OFFSET
from mpworkspace.terminal_ws import close_terminal_sockets_for_restart
from mpworkspace.tmux_ops import NativeSelectionBridge, ensure_systerm_key

_BUNDLE_FACTORIES: dict[str, tuple[str, str]] = {
    "transcripts": ("mptranscripts.bundle", "TranscriptsBundle"),
    "knowledge": ("mpknowledge.bundle", "KnowledgeBundle"),
    "compute": ("mpcompute.bundle", "ComputeBundle"),
    "explainer": ("mpexplainer.bundle", "ExplainerBundle"),
    "documents": ("mpdocuments.bundle", "DocumentsBundle"),
    "voice": ("mpvoice.bundle", "VoiceBundle"),
    "notifications": ("mpnotifications.bundle", "NotificationsBundle"),
    "control-panel": ("mpworkspace.control_panel", "ControlPanelBundle"),
}
_PROVIDER_ORDER = ("transcripts", "knowledge", "documents", "compute")
_SETTINGS_CODECS = {".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".json": "json"}
_UPLOAD_MAX_BODY = 2 * 1024**3 + 1024**2
_MAX_BUFFER = 64 * 1024**2
_NOFILE_TARGET = 8192


def parse_subport_upstreams(entries: Sequence[str]) -> dict[str, str]:
    """Parse repeatable NAME=URL --subport-upstream overrides into a validated mapping."""
    parsed: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, str) or "=" not in entry:
            raise ValueError(f"Expected NAME=URL for --subport-upstream, got: {entry!r}")
        name, url = entry.split("=", 1)
        clean_name = name.strip().lower()
        clean_url = url.strip()
        if not clean_name or not clean_url:
            raise ValueError(f"Invalid --subport-upstream entry: {entry!r}")
        parsed[clean_name] = clean_url
    return parsed


def load_bundle_settings(
    path: Path,
    *,
    home: Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load per-bundle settings (YAML, TOML or JSON) keyed by known bundle names.

    Expands ``{home}``, ``{config_dir}`` (the settings file's directory), and
    ``{state_dir}`` (when provided) in string values.
    """
    from mpworkspace.control_panel.settings import expand_bundle_templates

    codec = _SETTINGS_CODECS.get(path.suffix.lower())
    if codec is None:
        raise ValueError("--bundle-settings must end in .yaml, .yml, .toml or .json.")
    resolved = path.expanduser().resolve()
    try:
        value = SnapshotLoader(ResourceSpec(path=resolved, codec=codec)).load().value
    except ManifestError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(value, Mapping):
        raise ValueError("Bundle settings must be a mapping of bundle name to settings mapping.")
    settings: dict[str, dict[str, Any]] = {}
    for raw_name, section in value.items():
        name = str(raw_name).strip().lower()
        if name not in _BUNDLE_FACTORIES:
            raise ValueError(f"Bundle settings name an unknown bundle: {raw_name!r}")
        if not isinstance(section, Mapping):
            raise ValueError(f"Bundle settings for {raw_name!r} must be a mapping.")
        settings[name] = expand_bundle_templates(
            _plain(section),
            home=home,
            config_dir=resolved.parent,
            state_dir=state_dir,
        )
    return settings


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _format_origin(host: str, port: int) -> str:
    stripped = host.strip()
    if ":" in stripped and not stripped.startswith("["):
        return f"http://[{stripped}]:{port}"
    return f"http://{stripped}:{port}"


def load_optional_bundles(
    names: Sequence[str],
    config: WorkspaceConfig,
) -> list[OptionalBundle]:
    """Import and instantiate enabled bundles; each factory reads config.bundle_settings[name]."""
    ordered: list[str] = []
    seen: set[str] = set()
    for raw_name in names:
        name = raw_name.strip().lower()
        if name in seen:
            continue
        if name not in _BUNDLE_FACTORIES:
            raise ValueError(f"Unknown optional bundle: {raw_name!r}")
        seen.add(name)
        ordered.append(name)

    # Providers first: the explainer borrows transcript, knowledge, iCloud, and compute services.
    ordered = [n for n in _PROVIDER_ORDER if n in seen] + [n for n in ordered if n not in _PROVIDER_ORDER]

    loaded: list[OptionalBundle] = []
    by_name: dict[str, Any] = {}
    try:
        for name in ordered:
            module_name, cls_name = _BUNDLE_FACTORIES[name]
            bundle_cls = getattr(import_module(module_name), cls_name)
            kwargs: dict[str, Any] = {}
            if name == "explainer":
                store = getattr(by_name.get("transcripts"), "store", None)
                services = getattr(by_name.get("knowledge"), "services", None)
                documents = by_name.get("documents")
                compute = by_name.get("compute")
                if store is not None:
                    kwargs["transcript_port"] = store
                if services is not None:
                    kwargs["knowledge_services"] = services
                if documents is not None:
                    fetcher = getattr(documents, "fetcher", None)
                    formatter = getattr(documents, "icloud_context_formatter", None)
                    if fetcher is not None:
                        kwargs["icloud_materializer"] = fetcher
                    if callable(formatter):
                        kwargs["icloud_context_formatter"] = formatter
                if compute is not None:
                    compute_svc = getattr(compute, "service", None)
                    if compute_svc is not None:
                        kwargs["compute_service"] = compute_svc
                    port = getattr(config, "public_port", None)
                    if isinstance(port, int) and port > 0:
                        kwargs["compute_mcp_url"] = f"http://127.0.0.1:{port}/mcp/compute"
            bundle = bundle_cls.from_workspace_config(config, **kwargs)
            loaded.append(bundle)
            by_name[name] = bundle
        wire_bundle_peers(by_name)
    except BaseException:
        for bundle in reversed(loaded):
            try:
                bundle.close()
            except Exception as exc:  # report and continue releasing the remaining bundles
                sys.stderr.write(f"[workspace] bundle close failed during startup rollback: {exc}\n")
        raise
    return loaded


def wire_terminal_presence(bundles: Mapping[str, Any], sockets: Mapping[str, Any]) -> bool:
    """Give the notifications desktop leg the entrances of live main-terminal sockets (legacy banner rule)."""
    notifications = bundles.get("notifications")
    setter = getattr(notifications, "set_terminal_presence", None)
    if not callable(setter) or getattr(notifications, "desktop", None) is None:
        return False

    def presence() -> list[str]:
        return [handler.entrance for handler in list(sockets.values()) if getattr(handler, "channel", None) == "main"]

    setter(presence)
    return True


def wire_bundle_peers(bundles: Mapping[str, Any]) -> list[str]:
    """Connect enabled bundles to each other; a link whose peer is disabled is skipped."""
    wired: list[str] = []
    notifications, voice = bundles.get("notifications"), bundles.get("voice")
    add_listener = getattr(notifications, "add_ring_listener", None)
    bridge = getattr(voice, "ingest_push_bridge", None)
    if callable(add_listener) and callable(bridge):
        add_listener(bridge)
        wired.append("notifications->voice")
    set_alert_sink = getattr(bundles.get("control-panel"), "set_alert_sink", None)
    service_alert = getattr(notifications, "service_alert", None)
    if callable(set_alert_sink) and callable(service_alert):
        set_alert_sink(service_alert)
        wired.append("control-panel->notifications")
    # The explain panel's knowledge_mcp toggle (explain-config.json) gates the knowledge bundle's
    # model-facing MCP tools; registering syncs the persisted value at once, then on every change.
    explainer, knowledge = bundles.get("explainer"), bundles.get("knowledge")
    set_listener = getattr(explainer, "set_knowledge_mcp_listener", None)
    set_kb_mcp = getattr(knowledge, "set_knowledge_mcp_enabled", None)
    if callable(set_listener) and callable(set_kb_mcp):
        set_listener(set_kb_mcp)
        wired.append("explainer->knowledge_mcp")
    return wired


def resolve_claude_select(command: str) -> str:
    """Resolve the claude-select launcher to an absolute executable path or raise ValueError."""
    resolved = command if Path(command).is_absolute() else shutil.which(command)
    if not resolved or not Path(resolved).is_file():
        raise ValueError(f"claude-select launcher not found: {command!r}")
    return str(resolved)


def _build_terminal_service(
    config: WorkspaceConfig,
    *,
    use_pty: bool,
    use_tmux: bool = False,
    server_url: str | None = None,
) -> PtyTerminalService | None:
    """Build the PTY service; tmux mode runs claude-select for /ws and claude-select --shell for /ws/sys."""
    if not use_pty:
        return None
    if not use_tmux:
        return PtyTerminalService(config)
    if config.claude_select is None or server_url is None:
        raise ValueError("--use-tmux requires a resolved claude-select launcher and server URL.")
    commands = build_web_terminal_commands(config, server_url=server_url, claude_select=config.claude_select)
    return PtyTerminalService(
        config,
        commands=commands,
        sys_selection_bridge=NativeSelectionBridge(socket_name=config.tmux_socket),
    )


def raise_open_file_limit(target: int = _NOFILE_TARGET) -> None:
    """Raise RLIMIT_NOFILE's soft limit (launchd defaults to 256) up to target within the hard limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = target if hard == resource.RLIM_INFINITY else min(hard, target)
    if soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))


def _close_quietly(items: Sequence[Any]) -> None:
    for item in items:
        try:
            item.close()
        except OSError:
            continue


async def _close_server_app(app: web.Application) -> None:
    """Release the workspace app and its one client shared with the serve entrance."""
    try:
        await app.settings["workspace_app_proxy_client"].aclose()
    finally:
        close_workspace_app(app)


async def run_server(
    config: WorkspaceConfig,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    extra_hosts: Sequence[str] = (),
    serve_offset: int | None = DEFAULT_SERVE_OFFSET,
    enable_bundles: Sequence[str] = (),
    use_pty: bool = True,
    use_tmux: bool = False,
    enable_proxies: bool = False,
    subport_upstreams: Mapping[str, str] | None = None,
    background: bool = False,
    stop_event: asyncio.Event | None = None,
    on_listening: object | None = None,
) -> int:
    """Serve the workspace, its serve entrance and optional sub-port proxies until stop_event or signal."""
    sockets: list = []
    extra_servers: list[tuple[HTTPServer, web.Application | None, list]] = []
    main_apps: list[web.Application] = []
    proxy_apps: list[web.Application] = []
    bundles: list[OptionalBundle] = []
    terminal: PtyTerminalService | None = None
    app = None
    loops: BackgroundLoops | None = None
    announcements: list[tuple[str, str, int]] = []
    try:
        sockets = bind_sockets(port, address=host)
        bound_host = str(sockets[0].getsockname()[0])
        bound_port = int(sockets[0].getsockname()[1])
        config.use_tmux = bool(use_tmux and use_pty)
        config.public_port = bound_port
        if extra_hosts:
            merged_extras = list(dict.fromkeys((*config.extra_hosts, *(h.strip() for h in extra_hosts if h.strip()))))
            config.extra_hosts = tuple(merged_extras)
        main_origin = _format_origin(bound_host, bound_port)
        # Serve-map origins only exist for a fixed public port; ephemeral (test) ports skip the lookup.
        if port > 0:
            initial_origins = await asyncio.to_thread(allowed_origins, config)
        else:
            initial_origins = allowed_origins(config, dns_name=None, tailscale_ips=None)
        config.allowed_origins.update(initial_origins)
        loopback_url = f"http://127.0.0.1:{bound_port}"
        bundles = load_optional_bundles(enable_bundles, config)
        terminal = _build_terminal_service(config, use_pty=use_pty, use_tmux=use_tmux, server_url=loopback_url)
        code_owner = CodeOwnerService.for_config(config)
        app = create_workspace_app(config, terminal_service=terminal, code_owner=code_owner, bundles=bundles,
                                   serve_offset=serve_offset or DEFAULT_SERVE_OFFSET)
        app.settings["workspace_proxy_upstreams"] = subport_upstreams
        main_apps.append(app)
        wire_terminal_presence({getattr(b, "name", ""): b for b in bundles}, app.settings["workspace_sockets"])
        announcements.append(("listening", bound_host, bound_port))
        for extra in extra_hosts:
            try:
                extra_socks = bind_sockets(bound_port, address=extra)
            except OSError as exc:
                sys.stderr.write(f"[workspace] binding {extra}:{bound_port} failed (loopback only): {exc}\n")
                continue
            server = HTTPServer(app, max_body_size=_UPLOAD_MAX_BODY, max_buffer_size=_MAX_BUFFER)
            server.add_sockets(extra_socks)
            extra_servers.append((server, None, extra_socks))
        if serve_offset:
            serve_port = bound_port + serve_offset if port > 0 else 0
            serve_socks = bind_sockets(serve_port, address="127.0.0.1")
            serve_app = web.Application(app.settings["workspace_routes"], transforms=app.transforms,
                                        **{**app.settings, "serve_entrance": True})
            main_apps.append(serve_app)
            server = HTTPServer(serve_app, max_body_size=_UPLOAD_MAX_BODY, max_buffer_size=_MAX_BUFFER)
            server.add_sockets(serve_socks)
            extra_servers.append((server, None, serve_socks))
            announcements.append(("serve-entrance", "127.0.0.1", int(serve_socks[0].getsockname()[1])))
        if enable_proxies:
            proxy_origin = next(iter(sorted(config.allowed_origins)), main_origin)
            started = await start_subport_proxies(
                config,
                bound_port=bound_port,
                ephemeral=(port == 0),
                hosts=(host, *extra_hosts),
                serve_offset=serve_offset,
                code_owner=code_owner,
                auth=app.settings["workspace_auth"],
                main_origin=proxy_origin,
                upstreams=subport_upstreams,
                extra_specs=app.settings["workspace_web_apps"].to_subport_specs(bound_port),
            )
            proxy_apps.extend(started.apps)
            extra_servers.extend(started.servers)
            announcements.extend(started.announcements)
        if background or port > 0:
            bg_pool = app.settings.get("workspace_bg_pool") or app.settings["workspace_pool"]
            loops = BackgroundLoops(bg_pool)
            if background:
                loops.extend(core_background_jobs(
                    config=config, bundles=bundles, reading=app.settings["workspace_reading"],
                    tmux_socket=config.tmux_socket if use_tmux else None,
                    bell_url=f"{loopback_url}/api/push/bell" if use_tmux else None,
                ))
            if port > 0:
                proxy_origin = next(iter(sorted(config.allowed_origins)), main_origin)
                loops.add(BackgroundJob(
                    "tailnet-origins",
                    lambda: refresh_server_origins(
                        config,
                        apps=main_apps,
                        proxy_apps=proxy_apps,
                        main_origin=proxy_origin,
                        bound_port=bound_port,
                        force=False,
                    ),
                    interval_s=30.0,
                    initial_delay_s=5.0,
                    timeout_s=15.0,
                ))
        server = HTTPServer(app, max_body_size=_UPLOAD_MAX_BODY, max_buffer_size=_MAX_BUFFER)
        server.add_sockets(sockets)
    except BaseException:
        try:
            for pserver, _, psocks in reversed(extra_servers):
                pserver.stop()
                _close_quietly(psocks)
            for papp in reversed(proxy_apps):
                await close_subport_proxy_app(papp)
        finally:
            _close_quietly(sockets)
            if app is not None:
                await _close_server_app(app)
            else:
                if terminal is not None:
                    terminal.close()
                for bundle in reversed(bundles):
                    bundle.close()
        raise

    shutdown_event = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, shutdown_event.set)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                continue
        if loops is not None:
            loops.start()
        if callable(on_listening):
            for label, address, value in announcements:
                on_listening(label, address, value)
        await shutdown_event.wait()
        return bound_port
    finally:
        try:
            for sig in installed_signals:
                loop.remove_signal_handler(sig)
            if loops is not None:
                await loops.stop()
            close_terminal_sockets_for_restart(app.settings["workspace_sockets"])
            for pserver, _, _ in reversed(extra_servers):
                pserver.stop()
                await asyncio.wait_for(pserver.close_all_connections(), timeout=5.0)
            for papp in reversed(proxy_apps):
                await close_subport_proxy_app(papp)
        finally:
            server.stop()
            try:
                await asyncio.wait_for(server.close_all_connections(), timeout=5.0)
            finally:
                await _close_server_app(app)


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for python -m mpworkspace."""
    parser = argparse.ArgumentParser(prog="python -m mpworkspace", description="Run the local workspace server.",
                                     epilog="Subcommands: passwd, serve-map (run with --help for details).")
    parser.add_argument("--docs-root", type=Path, required=True, help="Contained workspace document root directory.")
    parser.add_argument("--state-dir", type=Path, required=True, help="Local persistent state directory.")
    parser.add_argument("--cache-dir", type=Path, required=True, help="Local regenerable cache directory.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host address (default: 127.0.0.1).")
    parser.add_argument("--extra-host", action="append", default=[],
                        help="Additional bind address for the main surface (repeatable; failures are not fatal).")
    parser.add_argument("--port", type=int, default=0, help="Bind port (default: 0 for ephemeral loopback port).")
    parser.add_argument("--serve-offset", type=int, default=DEFAULT_SERVE_OFFSET,
                        help="Loopback Tailscale-serve entrance at port+offset; 0 disables (default: 3).")
    parser.add_argument("--static-dir", type=Path, default=None, help="Optional static UI assets root directory.")
    parser.add_argument("--origin", action="append", default=[], help="Allowed browser Origin (repeatable).")
    parser.add_argument("--enable", action="append", default=[], help="Enable optional bundle by name (repeatable).")
    parser.add_argument("--bundle-settings", type=Path, default=None,
                        help="Per-bundle settings file (YAML, TOML or JSON) keyed by bundle name.")
    parser.add_argument("--web-apps-file", type=Path, default=None,
                        help="WebApp declarations (default: web-apps.yaml next to --bundle-settings).")
    parser.add_argument(
        "--ui-prefs-file",
        type=Path,
        default=None,
        help=(
            "User workspace UI preferences YAML file "
            "(default: sibling workspace-ui.yaml next to --bundle-settings, else <state-dir>/workspace-ui.yaml)."
        ),
    )
    parser.add_argument("--enable-proxies", action="store_true", help="Enable sub-port reverse proxy listeners.")
    parser.add_argument(
        "--subport-upstream",
        action="append",
        default=[],
        help="Override sub-port upstream URL in NAME=URL form (repeatable).",
    )
    parser.add_argument("--password-file", type=Path, default=None,
                        help="Password record file written by the passwd subcommand; required to exist when given.")
    parser.add_argument("--require-password", action="store_true",
                        help="Disable the loopback bypass so local requests must authenticate too.")
    parser.add_argument("--cookie-secret-file", type=Path, default=None,
                        help="Persistent 0600 cookie signing secret (default: <state-dir>/cookie-secret).")
    parser.add_argument("--systerm-key-file", type=Path, default=None,
                        help="Systerm panel HMAC key shared with claude-select (default: <state-dir>/systerm-panel.key).")
    parser.add_argument("--sessions-root", type=Path, default=Path("~/.claude/projects"),
                        help="Claude Code projects directory (default: ~/.claude/projects).")
    parser.add_argument("--no-pty", action="store_true", help="Disable real PTY spawning and keep base echo service.")
    parser.add_argument("--use-tmux", action="store_true",
                        help="Run claude-select for /ws and claude-select --shell for /ws/sys on the tmux socket.")
    parser.add_argument("--tmux-socket", default=DEFAULT_TMUX_SOCKET,
                        help=f"tmux socket name (-L) for terminals and window operations (default: {DEFAULT_TMUX_SOCKET}).")
    parser.add_argument("--claude-select", default="claude-select",
                        help="claude-select launcher command or path (default: claude-select on PATH).")
    parser.add_argument("--no-background", action="store_true", help="Do not start background maintenance loops.")
    return parser


def packaged_static_dir(
    module_file: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve the browser UI directory: ``MPWORKSPACE_STATIC_DIR``, packaged wheel ``web/``, ``MACTRL_SOURCE_DIR``, or monorepo checkout."""
    source_env = os.environ if env is None else env
    candidates: list[Path] = []
    env_static = (source_env.get("MPWORKSPACE_STATIC_DIR") or "").strip()
    if env_static:
        candidates.append(Path(env_static).expanduser().resolve())
    resolved_file = Path(module_file or __file__).resolve()
    candidates.append(resolved_file.parent / "web")
    source_dir = (source_env.get("MACTRL_SOURCE_DIR") or "").strip()
    if source_dir:
        candidates.append(Path(source_dir).expanduser().resolve() / "packages" / "web")
    if len(resolved_file.parents) > 3:
        candidates.append(resolved_file.parents[3] / "web")
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    return None


def build_config(args: argparse.Namespace) -> WorkspaceConfig:
    """Translate parsed CLI arguments into a validated WorkspaceConfig (reads secrets from files)."""
    for directory in (args.docs_root, args.state_dir, args.cache_dir):
        directory.mkdir(parents=True, exist_ok=True)
    state_dir = args.state_dir.resolve()
    origins = set(args.origin)
    extra_hosts = tuple(dict.fromkeys(h.strip() for h in (getattr(args, "extra_host", None) or ()) if str(h).strip()))
    if args.port > 0:
        if not origins:
            origins.add(_format_origin(args.host, args.port))
        for extra in extra_hosts:
            if extra not in ("0.0.0.0", "::", "[::]"):
                origins.add(_format_origin(extra, args.port))
    kwargs: dict[str, Any] = {}
    if args.password_file is not None:
        kwargs["password_record"] = read_password_file(args.password_file.expanduser())
    secret_file = args.cookie_secret_file.expanduser() if args.cookie_secret_file is not None else state_dir / "cookie-secret"
    key_file = args.systerm_key_file.expanduser() if args.systerm_key_file is not None else state_dir / "systerm-panel.key"
    ensure_systerm_key(key_file)
    claude_select = resolve_claude_select(args.claude_select) if args.use_tmux and not args.no_pty else None
    static_dir = args.static_dir.resolve() if args.static_dir is not None else packaged_static_dir()
    raw_ui_prefs = getattr(args, "ui_prefs_file", None)
    if raw_ui_prefs is not None:
        ui_prefs_file = raw_ui_prefs.expanduser().resolve()
    elif args.bundle_settings is not None:
        ui_prefs_file = args.bundle_settings.expanduser().resolve().parent / "workspace-ui.yaml"
    else:
        ui_prefs_file = state_dir / "workspace-ui.yaml"
    return WorkspaceConfig(
        docs_root=args.docs_root,
        state_dir=state_dir,
        cache_dir=args.cache_dir.resolve(),
        static_dir=static_dir,
        allowed_origins=origins,
        extra_hosts=extra_hosts,
        require_password=args.require_password,
        cookie_secret=load_or_create_cookie_secret(secret_file),
        tmux_socket=args.tmux_socket,
        sessions_root=args.sessions_root.expanduser(),
        claude_select=claude_select,
        systerm_key_path=key_file,
        ui_prefs_file=ui_prefs_file,
        web_apps_file=getattr(args, "web_apps_file", None),
        bundle_settings_file=args.bundle_settings,
        bundle_settings=(
            load_bundle_settings(args.bundle_settings, state_dir=state_dir)
            if args.bundle_settings is not None
            else {}
        ),
        **kwargs,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run an administrative subcommand, or parse server flags and serve until interrupted."""
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
        # HTTPX request logs include complete Web Push endpoint URLs. Keep only
        # the application's masked per-target diagnostics at the default level.
        logging.getLogger("httpx").setLevel(logging.WARNING)
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in ADMIN_COMMANDS:
        return run_admin(arguments)
    args = build_arg_parser().parse_args(arguments)
    try:
        raise_open_file_limit()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"[workspace] raising RLIMIT_NOFILE failed (continuing): {exc}\n")
    try:
        config = build_config(args)
        subport_upstreams = parse_subport_upstreams(args.subport_upstream)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"[workspace] refusing to start: {exc}\n")
        return 1

    def _announce(label: str, bound_host: str, bound_port: int) -> None:
        sys.stdout.write(f"{label} {_format_origin(bound_host, bound_port)}\n")
        sys.stdout.flush()

    asyncio.run(
        run_server(
            config,
            host=args.host,
            port=args.port,
            extra_hosts=args.extra_host,
            serve_offset=args.serve_offset,
            enable_bundles=args.enable,
            use_pty=not args.no_pty,
            use_tmux=args.use_tmux,
            enable_proxies=args.enable_proxies,
            subport_upstreams=subport_upstreams,
            background=not args.no_background,
            on_listening=_announce,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
