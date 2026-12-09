"""Single-instance standalone shell session and WebUI split-panel routing.

WebUI terminals identify themselves through CLAUDE_SELECT_CLIENT_ROLE before
claude-select execs into tmux; the role and the workspace loopback URL plus key
path are recorded as server options so later `run-shell` invocations can ask the
page to open or close its own split panel instead of switching sessions.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass

from .select_model import SelectContext, has_control_chars, valid_client
from .tmux_server import native_selection_config_path
from .tui_strings import ui

PANEL_PATH = "/api/systerm/panel"
PANEL_TS_HEADER = "X-Systerm-Panel-Ts"
PANEL_SIG_HEADER = "X-Systerm-Panel-Sig"
PANEL_MAC_SEPARATOR = b"\n"
PANEL_ACTIONS = frozenset({"open", "close", "toggle"})
PANEL_TIMEOUT_S = 2.0
MIN_PANEL_KEY_BYTES = 32
WEB_ROLE_OPTIONS: Mapping[str, str] = {"web-main": "@cs_web_main", "web-split": "@cs_web_split"}
_LOOPBACK_URL_RE = re.compile(r"http://127\.0\.0\.1:[0-9]{1,5}\Z")
_CLIENT_IDENTITY_RE = re.compile(r"/dev/\S+ [0-9]+\Z")
_SHELL_WRAPPER = '"$1" "$2"; shift 2; exec "$@" --shell-exited'
SHELL_ROW_FALLBACKS: Mapping[str, str] = {"@cs_shell_row0": ui("shell.row0_fallback"),
                                          "@cs_shell_row1": ui("shell.row1_fallback")}

OpenerFn = Callable[[urllib.request.Request, float], bytes]


@dataclass(frozen=True)
class WebClientEnv:
    """Self-declared WebUI terminal identity read once from the process environment."""

    role: str = ""
    url: str = ""
    key_path: str = ""
    native_selection: str = ""

    @classmethod
    def take_from(cls, env: MutableMapping[str, str]) -> WebClientEnv:
        """Pop the WebUI identity variables so a tmux server started here never inherits them."""
        return cls(role=env.pop("CLAUDE_SELECT_CLIENT_ROLE", ""), url=env.pop("CLAUDE_SELECT_WEB_URL", ""),
                   key_path=env.pop("CLAUDE_SELECT_WEB_KEY", ""),
                   native_selection=env.pop("CLAUDE_SELECT_NATIVE_SELECTION", ""))


@dataclass(frozen=True)
class WebClientRow:
    """A tmux client's identity (`tty pid`), registered workspace URL and key path, and role."""

    identity: str
    url: str
    key_path: str
    role: str


def sign_panel_request(key: bytes, timestamp: str, body: bytes) -> str:
    """Return the hex HMAC-SHA256 over `timestamp LF body` expected by the workspace (legacy envelope)."""
    return hmac.new(key, timestamp.encode("ascii") + PANEL_MAC_SEPARATOR + body, hashlib.sha256).hexdigest()


def note_web_client(ctx: SelectContext, web: WebClientEnv, *, tty: str | None = None, pid: int | None = None) -> bool:
    """Record this terminal's `tty pid` under its WebUI role option before exec into tmux."""
    option = WEB_ROLE_OPTIONS.get(web.role)
    if option is None:
        return False
    try:
        me = tty if tty is not None else os.ttyname(0)
    except OSError:
        return False
    if not me.startswith("/dev/") or has_control_chars(me):
        return False
    if not ctx.tmux.ok("set-option", "-s", "--", option, f"{me} {pid if pid is not None else os.getpid()}"):
        return False
    if web.url and web.key_path and not has_control_chars(web.url + web.key_path):
        ctx.tmux.ok("set-option", "-s", "--", "@cs_web_url", web.url)
        ctx.tmux.ok("set-option", "-s", "--", "@cs_web_key", web.key_path)
    return True


def _web_client_row(ctx: SelectContext, client: str) -> WebClientRow | None:
    """Return the registered WebUI identity of one named tmux client, or None."""
    if not client or not valid_client(client):
        return None
    sep = "\x1f"
    fmt = sep.join(("#{client_name}", "#{client_tty} #{client_pid}", "#{@cs_web_main}", "#{@cs_web_split}",
                    "#{@cs_web_url}", "#{@cs_web_key}"))
    for line in (ctx.tmux.out("list-clients", "-F", fmt) or "").splitlines():
        name, me, main, split, url, key = (line.split(sep) + [""] * 6)[:6]
        if name != client:
            continue
        if not _CLIENT_IDENTITY_RE.fullmatch(me):
            return None
        role = "web-split" if me == split else ("web-main" if me == main else "")
        return WebClientRow(identity=me, url=url, key_path=key, role=role)
    return None


def client_web_role(ctx: SelectContext, client: str) -> str:
    """Return `web-main`, `web-split`, or an empty string for any other terminal."""
    row = _web_client_row(ctx, client)
    return row.role if row else ""


def _default_opener(request: urllib.request.Request, timeout: float) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        exc.close()
        raise


def web_panel(
    ctx: SelectContext, action: str, client: str, *, opener: OpenerFn | None = None,
    now: Callable[[], float] = time.time,
) -> bool:
    """Ask the client's WebUI page to open, close, or toggle its split shell panel.

    True only when the loopback workspace confirms delivery to at least one page;
    every missing registration, malformed value, transport error, or refusal is False.
    """
    row = _web_client_row(ctx, client)
    if row is None or not row.url or not row.key_path:
        return False
    pid = row.identity.rsplit(" ", 1)[-1]
    if action not in PANEL_ACTIONS or not pid.isdigit() or not _LOOPBACK_URL_RE.fullmatch(row.url):
        return False
    try:
        with open(row.key_path, encoding="ascii") as handle:
            key = handle.read().strip().encode("ascii")
    except (OSError, UnicodeError):
        return False
    if len(key) < MIN_PANEL_KEY_BYTES:
        return False
    body = json.dumps({"action": action, "client_pid": int(pid)}, sort_keys=True, separators=(",", ":")).encode()
    timestamp = str(int(now()))
    request = urllib.request.Request(row.url + PANEL_PATH, data=body, method="POST", headers={
        "Content-Type": "application/json", PANEL_TS_HEADER: timestamp,
        PANEL_SIG_HEADER: sign_panel_request(key, timestamp, body)})
    try:
        reply = json.loads((opener or _default_opener)(request, PANEL_TIMEOUT_S) or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return False
    delivered = reply.get("delivered") if isinstance(reply, dict) else None
    return isinstance(reply, dict) and reply.get("ok") is True and isinstance(delivered, int) and delivered >= 1


def web_split_close(ctx: SelectContext, client: str) -> None:
    """Collapse a WebUI split panel, or show the manual hint when the page is unreachable."""
    if web_panel(ctx, "close", client):
        return
    if valid_client(client):
        ctx.tmux.ok("display-message", "-c", client, "--", ui("shell.split_close_hint"))


def ensure_shell_session(ctx: SelectContext, env: Mapping[str, str] | None = None) -> bool:
    """Create the single `shell` session lazily and give it the two-row status bar."""
    source = os.environ if env is None else env
    shell = ctx.shell_session
    if not ctx.tmux.ok("has-session", "-t", f"={shell}"):
        sh_bin = source.get("SHELL") or "/bin/zsh"
        if not os.access(sh_bin, os.X_OK):
            sh_bin = "/bin/zsh" if os.access("/bin/zsh", os.X_OK) else "/bin/sh"
        flag = "-f" if source.get("CLAUDE_SELECT_TEST_SHELL") else "-l"
        conf = ["-f", str(ctx.tmux_conf)] if ctx.tmux_conf else []
        if not ctx.tmux.ok(*conf, "new-session", "-d", "-s", shell, "-c", str(ctx.home), *ctx.spawn_env_args(),
                           "--", "/bin/sh", "-c", _SHELL_WRAPPER, "sh", sh_bin, flag, *ctx.self_argv):
            return False
    ctx.tmux.ok("set-option", "-t", f"={shell}:", "status", "2")
    for option, fallback in SHELL_ROW_FALLBACKS.items():
        if not (ctx.tmux.out("show-options", "-gqv", option) or "").strip():
            ctx.tmux.ok("set-option", "-g", "--", option, fallback)
    ctx.tmux.ok("set-option", "-t", f"={shell}:", "status-format[0]", "#{E:@cs_shell_row0}")
    ctx.tmux.ok("set-option", "-t", f"={shell}:", "status-format[1]", "#{E:@cs_shell_row1}")
    return True


def _resolve_client(ctx: SelectContext, client: str) -> str:
    """Return a validated explicit client name, or tmux's active client when omitted."""
    if client:
        return client if valid_client(client) else ""
    current = (ctx.tmux.out("display-message", "-p", "#{client_name}") or "").strip()
    return current if valid_client(current) else ""


def switch_client_to_code_if_shell(ctx: SelectContext, client: str, *, pane: str = "") -> int:
    """After a menu pick made on the shell session, return that client to `code`."""
    if not client and not pane:
        return 0
    if not client and ctx.client_session("", pane) != ctx.shell_session:
        return 0
    target = _resolve_client(ctx, client)
    if not target or ctx.client_session(target) != ctx.shell_session:
        return 0
    if client_web_role(ctx, target) == "web-split":
        if client:
            web_split_close(ctx, target)
        return 0
    ctx.tmux.ok("switch-client", "-c", target, "-t", f"={ctx.session}")
    return 0


def toggle_shell(ctx: SelectContext, client: str, *, pane: str = "", env: Mapping[str, str] | None = None) -> int:
    """Ctrl-B s: split collapses its panel; web main asks its page; others switch code <-> shell."""
    if client and not valid_client(client):
        return 1
    target = _resolve_client(ctx, client)
    if not target:
        return 1
    current = ctx.client_session(target, pane)
    role = client_web_role(ctx, target)
    if role == "web-split":
        web_split_close(ctx, target)
        return 0
    if current == ctx.shell_session:
        ctx.close_menu_panes(ctx.shell_session)
        ctx.tmux.ok("switch-client", "-c", target, "-t", f"={ctx.session}")
        return 0
    if role == "web-main" and web_panel(ctx, "toggle", target):
        return 0
    ctx.close_menu_panes(ctx.session)
    if not ensure_shell_session(ctx, env):
        return 1
    if not ctx.tmux.ok("switch-client", "-c", target, "-t", f"={ctx.shell_session}"):
        return 1
    ctx.tmux.ok("display-message", "-c", target, "--", ui("shell.entered"))
    return 0


def shell_back(ctx: SelectContext, client: str, *, pane: str = "") -> int:
    """Hide-shell button: only ever moves back to `code`, so a double click cannot bounce."""
    if client and not valid_client(client):
        return 1
    target = _resolve_client(ctx, client)
    if not target:
        return 0
    if client_web_role(ctx, target) == "web-split":
        web_split_close(ctx, target)
        return 0
    if ctx.client_session(target, pane) != ctx.shell_session:
        return 0
    ctx.close_menu_panes(ctx.shell_session)
    ctx.tmux.ok("switch-client", "-c", target, "-t", f"={ctx.session}")
    return 0


def shell_exited(ctx: SelectContext) -> int:
    """Before the last shell pane dies, send clients that came from `code` back to it."""
    panes = (ctx.tmux.out("list-panes", "-s", "-t", f"={ctx.shell_session}", "-F", "x") or "").splitlines()
    if len(panes) != 1:
        return 0
    sep = "\x1f"
    listing = ctx.tmux.out("list-clients", "-t", f"={ctx.shell_session}", "-F",
                           f"#{{client_name}}{sep}#{{client_last_session}}") or ""
    for line in listing.splitlines():
        name, _, last = line.partition(sep)
        if not name or last != ctx.session or not valid_client(name):
            continue
        if client_web_role(ctx, name) == "web-split":
            continue
        ctx.tmux.ok("switch-client", "-c", name, "-t", f"={ctx.session}")
    return 0


def open_shell(ctx: SelectContext, client: str, *, env: Mapping[str, str] | None = None) -> int:
    """Menu `>_ Shell`: web main asks its page, web split stays put, others switch to shell."""
    if client and not valid_client(client):
        return 1
    target = _resolve_client(ctx, client)
    role = client_web_role(ctx, target) if target else ""
    if role == "web-split":
        return 0
    if role == "web-main" and ctx.client_session(target) != ctx.shell_session and web_panel(ctx, "open", target):
        return 0
    if not ensure_shell_session(ctx, env):
        return 1
    if not target:
        return 1
    if not ctx.tmux.ok("switch-client", "-c", target, "-t", f"={ctx.shell_session}"):
        return 1
    ctx.tmux.ok("display-message", "-c", target, "--", ui("shell.entered"))
    return 0


def source_native_selection(ctx: SelectContext, web: WebClientEnv) -> bool:
    """Load the tmux native-selection bindings for a WebUI split that declared support."""
    if web.role != "web-split" or web.native_selection != "1":
        return True
    fragment = native_selection_config_path()
    if not os.access(fragment, os.R_OK):
        return False
    return ctx.tmux.ok("source-file", str(fragment))
