"""Workspace tmux operations: window strip, sessions, systerm panel gate, paste, and native selection.

All tmux and claude-select invocations are argv-only with bounded timeouts. Response shapes
and status codes follow the legacy workspace server so the browser front end is unchanged.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
from typing import Any

from mpcore.fs import iter_tail_lines_reverse, read_tail_lines, resolve_within_root, stat_passive, write_file_locked
from mpcore.http_guard import (
    DirectLoopbackPolicy,
    direct_loopback,
    is_loopback_host_header,
)
from mpcore.process import ProcessResult, descendants as _core_descendants, process_table as _core_process_table, run_argv
from mpcore.tmux import RunnerFn, TmuxClient, TmuxTarget
from mpcore.watch import WatchHub, WatchSubscription
from mpworkspace.config import WorkspaceConfig
from mpworkspace.selection import USER971_SEQ, USER972_SEQ, NativeSelectionBridge
from mpworkspace.session_titles import effective_title, head_cwd as _head_cwd
from mpworkspace.term_links import resolve_file_uri, resolve_path_link, split_docs_root
from mpworkspace.web_links import fetch_web_link
from mpworkspace.terminal import TerminalService
from mpworkspace.ui_text import ui_text

_SESSION_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SESSION_FILE_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$")
# Must start with '/' or an alphanumeric (never '-'), so a client name cannot become a flag.
_SAFE_CLIENT_NAME_RE = re.compile(r"^(?:/[A-Za-z0-9._/-]+|[A-Za-z0-9][A-Za-z0-9._/-]*)$")
_MAX_CLIENT_NAME_LEN = 128
_CREATE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# The tmux bell hook interpolates @proj into a double-quoted shell string.
_TMUX_PROJ_UNSAFE = '"`$\\'
_PANEL_LOOPBACK_POLICY = DirectLoopbackPolicy(
    peer_mode="strict",
    forbidden_headers=frozenset({
        "tailscale-user-login", "x-forwarded-for", "x-real-ip", "origin", "sec-fetch-site",
        "forwarded", "referer", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user",
        "x-forwarded-host", "x-forwarded-proto",
    }),
    forbidden_prefixes=(),
)
_PANEL_ACTIONS = frozenset({"open", "close", "toggle"})
_WINDOW_FMT = "#{window_index}\t#{window_active}\t#{window_bell_flag}\t#{window_name}\t#{@sid}\t#{@launcher}\t#{@tool}\t#{@proj}"


@dataclass(frozen=True)
class _WindowRow:
    index: int
    active: bool
    bell: bool
    name: str
    sid: str
    launcher: bool
    tool: str
    proj: str
_WATCH_CHANNEL = "mp_ws_tmux"
_WATCH_RECONCILE_S = 4.0
_WATCH_ERROR_BACKOFF_MIN_S = 0.15
_WATCH_ERROR_BACKOFF_MAX_S = 2.0
_WATCH_SNAPSHOT_TTL_S = 0.25
_PANEL_SKEW_SECONDS = 60
_PANEL_REPLAY_SECONDS = 120.0
_PANEL_REPLAY_CAP = 4096
_PANEL_MIN_KEY_BYTES = 32
_PASTE_MAX_CHARS = 1 << 20
_PASTE_BUFFER = "workspace-paste"
_SESSION_FILE_POSITIVE_TTL_S = 60.0
_SESSION_FILE_NEGATIVE_TTL_S = 10.0
_SESS_LIMIT = 40
_SESS_SCAN = 80
_SESS_FALLBACK = 5
_SESS_HEAD_LINES = 500
_SESS_HEAD_MAX_BYTES = 16 * 1024 * 1024
_MATH_WINDOW_BYTES = 4_000_000
_MATH_SCAN_MAX_BYTES = 64_000_000
_MATH_MAX_BLOCKS = 200
_MATH_MAX_CHARS = 600_000
_MATH_PRELOAD_MAX_WINDOWS = 16
_MATH_PRELOAD_BLOCKS = 24
_MATH_PRELOAD_CHARS = 120_000

__all__ = [
    "USER971_SEQ", "USER972_SEQ", "NativeSelectionBridge", "PanelRejected", "TmuxWorkspaceOps",
    "ensure_systerm_key", "is_loopback_host_header", "mangle_project_dir", "process_descendants",
    "unmangle_project_dir", "unsafe_tmux_project", "verify_panel_envelope",
]

InputRunnerFn = Callable[[Sequence[str], bytes], ProcessResult]
Reply = tuple[int, dict[str, Any]]


class PanelRejected(Exception):
    """A systerm panel request refused with a legacy status code and reason token."""

    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status
        self.why = why


def _run_default(argv: Sequence[str]) -> ProcessResult:
    return run_argv(argv, timeout=10.0)


def _run_with_input(argv: Sequence[str], data: bytes) -> ProcessResult:
    return run_argv(argv, timeout=8.0, input_bytes=data)


def _text(result: ProcessResult) -> str:
    return result.stdout.decode("utf-8", errors="replace")


def _why(result: ProcessResult) -> str:
    text = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
    return text or f"rc={result.returncode}"


def _is_safe_client_name(name: str) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= _MAX_CLIENT_NAME_LEN
        and ".." not in name
        and _SAFE_CLIENT_NAME_RE.fullmatch(name) is not None
    )


def unsafe_tmux_project(path: str) -> bool:
    """Report whether a path cannot be stored in a tmux window's @proj option safely."""
    return not isinstance(path, str) or bool(_CREATE_CONTROL_RE.search(path)) or any(c in path for c in _TMUX_PROJ_UNSAFE)


def _tmux_cli_literal(value: str) -> str:
    # tmux still treats a trailing semicolon in argv as a command separator.
    return value[:-1] + r"\;" if value.endswith(";") else value


def _assistant_blocks(raw: str | bytes) -> list[str]:
    if isinstance(raw, bytes):
        if b'"assistant"' not in raw or b'"text"' not in raw:
            return []
    elif '"assistant"' not in raw or '"text"' not in raw:
        return []
    try:
        record = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(record, dict) or record.get("type") != "assistant" or record.get("isSidechain"):
        return []
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [
        block["text"] for block in (content if isinstance(content, list) else ())
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]


def _window_client_mode(tool: str, proj: str, sid: str) -> str:
    """Derive the client/mode token for a non-launcher tmux window."""
    if tool == "direct-claude":
        return "claude-direct"
    if tool == "direct-codex":
        return "codex"
    if tool == "direct-agy":
        return "agy"
    if tool:
        return "tool"
    if proj or sid:
        return "claude-gw"
    return ""


def mangle_project_dir(path: str) -> str:
    """Encode an absolute path the way Claude Code names its projects directory entries."""
    return re.sub(r"[^a-zA-Z0-9]", "-", path)


def unmangle_project_dir(dirname: str, hint: str) -> str | None:
    """Walk up from a recorded cwd until its encoding equals the projects directory name."""
    current = hint
    while True:
        encoded = mangle_project_dir(current)
        if encoded == dirname:
            return current
        if len(encoded) > 200 and len(dirname) > 200 and encoded[:200] == dirname[:200]:
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _read_ps_table(runner: RunnerFn) -> dict[int, tuple[int, str]]:
    """Observe the all-users process table via mpcore.process.process_table, accepting 2-col test fixtures."""
    res = runner(["/bin/ps", "-Ao", "pid=,ppid=,comm="])
    if res.timed_out or res.returncode != 0:
        raise RuntimeError("ps failed while reading the process table")
    table: dict[int, tuple[int, str]] = {}
    for line in _text(res).splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) == 3 else "")
    return table


def process_descendants(root: int, runner: RunnerFn | None = None) -> set[int]:
    """Return root plus every descendant PID from one bounded ``ps`` snapshot."""
    anchor = int(root)
    try:
        table = _core_process_table(all_users=True) if runner is None else _read_ps_table(runner)
    except RuntimeError:
        return {anchor}
    return {anchor} | {pid for pid, _ in _core_descendants(anchor, table, include_root=True)}


def ensure_systerm_key(path: Path) -> Path:
    """Create the systerm panel HMAC key once (64 hex chars, 0600); never rotate an existing key."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if target.exists():
        os.chmod(target, 0o600)
        return target
    try:
        write_file_locked(target, (secrets.token_hex(32) + "\n").encode("ascii"), mode="create_exclusive",
                          file_mode=0o600)
    except FileExistsError:
        os.chmod(target, 0o600)
    return target


def verify_panel_envelope(key: bytes, ts_header: str, sig_header: str, raw_body: bytes, *, now: float) -> bool:
    """Check HMAC-SHA256(key, ts + "\\n" + body) as hex with a +-60 s freshness window."""
    if not isinstance(ts_header, str) or not re.fullmatch(r"[0-9]{1,12}", ts_header):
        return False
    if not isinstance(sig_header, str) or not re.fullmatch(r"[0-9a-f]{64}", sig_header):
        return False
    if abs(now - int(ts_header)) > _PANEL_SKEW_SECONDS:
        return False
    expected = hmac.new(key, ts_header.encode("ascii") + b"\n" + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig_header)


class TmuxWorkspaceOps:
    """Window strip, sessions, systerm panel gate, paste and term helpers over one tmux socket."""

    def __init__(
        self,
        config: WorkspaceConfig,
        terminal: TerminalService,
        *,
        tmux_client: TmuxClient | None = None,
        runner: RunnerFn | None = None,
        input_runner: InputRunnerFn | None = None,
        sessions_root: Path | None = None,
        systerm_key_path: Path | None = None,
        clock: Callable[[], float] = time.time,
        egress_resolver: Callable[[str], Sequence[str]] | None = None,
        code_session: str = "code",
        shell_session: str = "shell",
        tmux_bin: str = "tmux",
        claude_select: str | None = None,
        tmux_enabled: bool | None = None,
        tmux_tmpdir: Path | None = None,
        transcript_store: Any = None,
    ) -> None:
        self._config = config
        self._tmux_enabled = config.use_tmux if tmux_enabled is None else bool(tmux_enabled)
        self._tmux_tmpdir = tmux_tmpdir
        self._terminal = terminal
        self._runner: RunnerFn = runner if runner is not None else _run_default
        self._input_runner: InputRunnerFn = input_runner if input_runner is not None else _run_with_input
        self._tmux_bin = tmux_bin
        self._socket = config.tmux_socket
        self._code_session = code_session
        self._shell_session = shell_session
        self._tmux = tmux_client if tmux_client is not None else TmuxClient(
            TmuxTarget(socket=self._socket, session=f"={code_session}"), runner=self._runner, tmux_bin=tmux_bin,
        )
        if sessions_root is not None:
            self._sessions_root = Path(sessions_root)
        elif config.sessions_root is not None:
            self._sessions_root = Path(config.sessions_root)
        else:
            self._sessions_root = config.state_dir / "sessions"
        self._jobs_root = self._sessions_root.parent / "jobs"
        self._systerm_key_path = (
            Path(systerm_key_path) if systerm_key_path is not None else config.resolved_systerm_key_path()
        )
        self._claude_select = claude_select if claude_select is not None else config.claude_select
        self._transcript_store = transcript_store
        self._clock = clock
        self._egress_resolver = egress_resolver
        self._panel_seen: OrderedDict[str, float] = OrderedDict()
        self._panel_lock = threading.Lock()
        self._sid_cache: dict[str, tuple[Path | None, float]] = {}
        self._sid_lock = threading.Lock()
        self._client_pid_cache: dict[int, tuple[tuple[str, ...], int]] = {}
        self._client_pid_lock = threading.Lock()
        self._watch_hub = WatchHub(
            replay_capacity=16,
            queue_capacity=16,
            on_overflow="resync",
            snapshot_fn=self._watch_snapshot,
        )
        self._watch_lock = threading.Lock()
        self._watch_subs = 0
        self._watch_gen = 0
        self._watch_loop: asyncio.AbstractEventLoop | None = None
        self._watch_stop = threading.Event()
        self._watch_wake = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._watch_proc: subprocess.Popen[bytes] | None = None
        self._watch_refresh_dirty = False
        self._watch_refresh_running = False
        self._last_ws_key = ""
        self._last_ws_payload: dict[str, Any] = {"type": "windows", "ok": False, "ws": []}
        self._last_ws_at = 0.0

    @property
    def sessions_root(self) -> Path:
        """Return the Claude Code projects directory scanned for session transcripts."""
        return self._sessions_root

    @property
    def tmux_enabled(self) -> bool:
        """Report whether this server may run tmux commands (``--use-tmux``)."""
        return self._tmux_enabled

    def _disabled_result(self, argv: Sequence[str]) -> ProcessResult:
        return ProcessResult(argv=list(argv), returncode=1, stdout=b"", stderr=ui_text("term.tmux.disabled").encode("utf-8"),
                             timed_out=False, duration_ms=0.0)

    def _run_tmux(self, *args: str, socket_args: Sequence[str] | None = None) -> ProcessResult:
        # Always invoke through self._tmux_bin + socket args (or TmuxClient for configured default).
        if not self._tmux_enabled:
            return self._disabled_result([self._tmux_bin, *(socket_args or ("-L", self._socket)), *args])
        if socket_args is None and self._tmux_tmpdir is None and self._runner is _run_default:
            return self._tmux._run([*self._tmux._base_argv(), *args])
        argv = [self._tmux_bin, *(socket_args if socket_args is not None else ("-L", self._socket)), *args]
        if self._tmux_tmpdir is not None and self._runner is _run_default:
            return run_argv(argv, timeout=10.0, env={**os.environ, "TMUX_TMPDIR": str(self._tmux_tmpdir)})
        return self._runner(argv)

    def _claude_select_bin(self) -> str | None:
        candidate = self._claude_select
        if not candidate:
            return None
        resolved = candidate if os.path.isabs(candidate) else shutil.which(candidate)
        if resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return resolved
        return None

    def _session_pid(self, channel: str) -> int | None:
        session_for = getattr(self._terminal, "session_for", None)
        session = session_for(channel) if callable(session_for) else None
        if session is None or session.eof_reached():
            return None
        return session.pid

    def session_file(self, sid: str) -> Path | None:
        """Return the unique transcript for a session UUID under the projects root, cached briefly."""
        if not isinstance(sid, str) or not _SESSION_UUID_RE.fullmatch(sid):
            return None
        now = time.monotonic()
        with self._sid_lock:
            hit = self._sid_cache.get(sid)
            if hit is not None:
                path, expires = hit
                if now < expires and (path is None or (path.is_file() and not path.is_symlink())):
                    return path
        try:
            found = [self._sessions_root / name / f"{sid}.jsonl" for name in os.listdir(self._sessions_root)]
        except OSError:
            return None
        found = [path for path in found if path.is_file() and not path.is_symlink()]
        result = found[0] if len(found) == 1 else None
        with self._sid_lock:
            if len(self._sid_cache) >= 256:
                self._sid_cache.pop(next(iter(self._sid_cache)))
            ttl = _SESSION_FILE_POSITIVE_TTL_S if result else _SESSION_FILE_NEGATIVE_TTL_S
            self._sid_cache[sid] = (result, now + ttl)
        return result

    # ── window strip ──────────────────────────────────────────────────────

    def _query_windows(self, fmt: str, fields: tuple[str, ...]) -> tuple[ProcessResult, list[_WindowRow]]:
        """Query =code windows via ``fmt`` and project columns named by ``fields`` into ``_WindowRow``."""
        res = self._run_tmux("list-windows", "-t", f"={self._code_session}", "-F", fmt)
        if res.timed_out or res.returncode != 0:
            return res, []
        # 4-col vs 8-col test fixtures: split_max keeps trailing window_name intact.
        rows: list[_WindowRow] = []
        max_split = len(fields) - 1
        for line in _text(res).splitlines():
            parts = line.split("\t", max_split)
            if not parts or not parts[0].isdigit():
                continue
            by_name = {field: parts[i] for i, field in enumerate(fields) if i < len(parts)}
            idx = int(by_name["index"])
            name = by_name.get("name", "")
            launcher = by_name.get("launcher", "").strip() == "1" or (idx == 0 and name.strip() == "menu")
            rows.append(_WindowRow(
                index=idx,
                active=by_name.get("active", "").strip() == "1",
                bell=by_name.get("bell", "").strip() == "1",
                name=name,
                sid=by_name.get("sid", "").strip(),
                launcher=launcher,
                tool=by_name.get("tool", "").strip(),
                proj=by_name.get("proj", "").strip(),
            ))
        return res, rows

    def list_windows(self) -> Reply:
        """List =code windows: 200 {ok, ws}; tmux absent 200 {ok:false, why}; timeout 504."""
        res, rows = self._query_windows(
            _WINDOW_FMT, ("index", "active", "bell", "name", "sid", "launcher", "tool", "proj"),
        )
        if res.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if res.returncode != 0:
            return 200, {"ok": False, "why": _why(res)}
        windows: list[dict[str, Any]] = []
        for w in rows:
            title = ""
            if w.sid and not w.launcher:
                path = self.session_file(w.sid)
                title = effective_title(path, w.sid, self._jobs_root) if path is not None else ""
            row: dict[str, Any] = {
                "i": w.index,
                "active": w.active,
                "bell": w.bell,
                "name": title if (title and not w.launcher) else w.name,
                "title": title or w.name,
            }
            if w.launcher:
                row["launcher"] = True
            else:
                mode = _window_client_mode(w.tool, w.proj, w.sid)
                if mode:
                    row["mode"] = mode
            windows.append(row)
        return 200, {"ok": True, "ws": windows}

    def select_window(self, index: int) -> Reply:
        """Select window ``index`` of =code: 200 {ok}; tmux failure 200 {ok:false, why}; timeout 504."""
        if type(index) is not int or index < 0:
            raise ValueError("Window index must be a non-negative integer.")
        res = self._run_tmux("select-window", "-t", f"={self._code_session}:{index}")
        if res.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if res.returncode != 0:
            return 200, {"ok": False, "why": _why(res)}
        self._notify_windows_changed()
        return 200, {"ok": True}

    def open_menu(self) -> Reply:
        """Open the menu on the web terminal's tmux client unless it already shows the launcher."""
        res = self._run_tmux(
            "list-clients", "-t", f"={self._code_session}", "-F",
            "#{client_name}\t#{client_pid}\t#{socket_path}\t#{session_name}\t"
            "#{client_width}\t#{client_height}\t#{window_width}\t#{window_height}\t#{window_id}\t#{@launcher}",
        )
        if res.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if res.returncode != 0:
            return 200, {"ok": False, "why": _why(res)}
        clients: list[tuple[str, int, str, str, bool]] = []
        for line in _text(res).splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].strip():
                popup_ctx = ""
                if len(parts) >= 10 and parts[3].strip():
                    popup_ctx = "|".join(p.strip() for p in parts[3:10])
                clients.append((
                    parts[0].strip(),
                    int(parts[1]) if parts[1].strip().isdigit() else 0,
                    parts[2].strip() if len(parts) >= 3 else "",
                    popup_ctx,
                    len(parts) >= 10 and parts[9].strip() == "1",
                ))
        if not clients:
            return 200, {"ok": False, "why": ui_text("term.tmux.no_client")}
        chosen = clients[0]
        pty_pid = self._session_pid("main")
        if pty_pid is not None:
            cached = None
            with self._client_pid_lock:
                cached = self._client_pid_cache.get(int(pty_pid))
            if cached is not None:
                matched = next((item for item in clients if item[1] == cached[1]), None)
                if matched is not None:
                    chosen = matched
                else:
                    cached = None
            if cached is None:
                tree = process_descendants(pty_pid, self._runner)
                chosen = next((item for item in clients if item[1] in tree), chosen)
                if chosen[1] in tree:
                    with self._client_pid_lock:
                        self._client_pid_cache[int(pty_pid)] = (("-L", self._socket), chosen[1])
        name, _, sock_path, popup_ctx, launcher = chosen
        if launcher:
            return 200, {"ok": True}
        if not _is_safe_client_name(name):
            return 200, {"ok": False, "why": "invalid tmux client name"}
        cs_bin = self._claude_select_bin()
        if cs_bin is None:
            return 503, {"ok": False, "why": ui_text("term.tmux.claude_select_missing")}
        prefixes: list[str] = []
        if sock_path:
            prefixes.append(f"CLAUDE_SELECT_SOCKET_PATH={shlex.quote(sock_path)}")
        if popup_ctx:
            prefixes.append(f"CS_POPUP_CTX={shlex.quote(popup_ctx)}")
        command = " ".join([*prefixes, shlex.quote(cs_bin), "--popup", shlex.quote(name)])
        step = self._run_tmux("run-shell", "-b", command)
        if step.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if step.returncode != 0:
            return 200, {"ok": False, "why": _why(step)}
        return 200, {"ok": True, "client": name}

    def compact_windows(self) -> Reply:
        """Renumber code windows only when the effective base-index preserves slot 0."""
        if not self._tmux_enabled:
            return 200, {"ok": False, "why": "tmux disabled"}
        res, rows = self._query_windows("#{window_index}\t#{@launcher}", ("index", "launcher"))
        if res.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if res.returncode != 0:
            return 200, {"ok": False, "why": _why(res)}
        target = f"={self._code_session}"
        res = self._run_tmux("show-options", "-A", "-v", "-t", f"{target}:", "base-index")
        if res.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if res.returncode != 0:
            return 200, {"ok": False, "why": _why(res)}
        base_index = _text(res).strip()
        zero = next((row for row in rows if row.index == 0), None)
        if not ((base_index == "0" and zero is not None and zero.launcher)
                or (base_index == "1" and zero is None)):
            return 200, {"ok": False, "why": "Cannot compact without changing the reserved launcher slot 0."}
        res = self._run_tmux("move-window", "-r", "-t", target)
        if res.timed_out:
            return 504, {"ok": False, "why": "timeout"}
        if res.returncode != 0:
            return 200, {"ok": False, "why": _why(res)}
        self._notify_windows_changed()
        return 200, {"ok": True}

    def refit_clients(self, before: Mapping[str, Any] | None = None, after: Mapping[str, Any] | None = None) -> Reply:
        """Ask tmux to repaint every client (refresh-client -t each) and report honestly."""
        if not self._tmux_enabled:
            return 200, {"ok": True, "repainted": False, "why": ui_text("term.tmux.no_client")}
        listed = self._run_tmux("list-clients", "-F", "#{client_name}")
        names = [line.strip() for line in _text(listed).splitlines() if line.strip()] if not listed.timed_out else []
        if listed.timed_out or listed.returncode != 0 or not names:
            why = ui_text("term.tmux.no_client") if (not listed.timed_out and listed.returncode == 0) else (
                ui_text("term.tmux.list_clients_failed", rc="timeout" if listed.timed_out else listed.returncode))
            return 200, {"ok": True, "repainted": False, "why": why}
        done = 0
        for name in names:
            if not _is_safe_client_name(name):
                continue
            step = self._run_tmux("refresh-client", "-t", name)
            if step.returncode == 0 and not step.timed_out:
                done += 1
        return 200, {"ok": True, "repainted": done > 0, "clients": len(names),
                     "why": "" if done else ui_text("term.tmux.refresh_failed")}

    # ── sessions ──────────────────────────────────────────────────────────

    def _open_windows(self) -> tuple[list[tuple[int, str, str, bool, str]], list[int]]:
        res, rows = self._query_windows(
            "#{window_index}\t#{@sid}\t#{@proj}\t#{window_active}\t#{window_name}\t#{@launcher}",
            ("index", "sid", "proj", "active", "name", "launcher"),
        )
        if res.timed_out or res.returncode != 0:
            return [], []
        work_indices = sorted(w.index for w in rows if not w.launcher and w.index >= 1)
        windows = sorted(
            (
                (w.index, w.sid, os.path.realpath(w.proj) if w.proj else "", w.active, w.name.strip())
                for w in rows if not w.launcher
            ),
            key=lambda item: item[0],
        )
        return windows, work_indices

    def list_sessions(self) -> dict[str, Any]:
        """Recent Claude projects under docs_root: open tmux windows pinned by window index, then closed by mtime."""
        docs_real = os.path.realpath(self._config.docs_root)
        open_wins, work_indices = self._open_windows()
        wins_by_sid: dict[str, list[tuple[int, str, str, bool, str]]] = {}
        wins_by_proj: dict[str, list[tuple[int, str, str, bool, str]]] = {}
        open_mangled: set[str] = set()
        for win in open_wins:
            _, w_sid, w_proj, _, _ = win
            if w_sid:
                wins_by_sid.setdefault(w_sid, []).append(win)
            if w_proj:
                wins_by_proj.setdefault(w_proj, []).append(win)
                open_mangled.add(mangle_project_dir(w_proj))

        root = self._sessions_root
        try:
            names = os.listdir(root)
        except OSError:
            names = []
        candidates: list[tuple[float, str, list[tuple[float, Path]]]] = []
        for name in names:
            sub = root / name
            files: list[tuple[float, Path]] = []
            try:
                with os.scandir(sub) as entries:
                    for entry in entries:
                        if _SESSION_FILE_RE.match(entry.name) and entry.is_file(follow_symlinks=False):
                            try:
                                files.append((entry.stat(follow_symlinks=False).st_mtime, Path(entry.path)))
                            except OSError:
                                continue
            except OSError:
                continue
            if files:
                files.sort(reverse=True)
                candidates.append((files[0][0], name, files))
        candidates.sort(reverse=True)

        open_rows: list[tuple[int, dict[str, Any]]] = []
        closed_rows: list[dict[str, Any]] = []
        seen_reals: set[str] = set()

        for rank_idx, (mtime, dirname, ranked_pairs) in enumerate(candidates):
            is_open_candidate = (
                dirname in open_mangled
                or any(path.name[:-len(".jsonl")] in wins_by_sid for _, path in ranked_pairs)
            )
            if rank_idx >= _SESS_SCAN and not is_open_candidate:
                continue
            ranked = [path for _, path in ranked_pairs]
            path_by_sid = {path.name[:-len(".jsonl")]: (mt, path) for mt, path in ranked_pairs}

            # Prefer an open window's transcript when extracting cwd so a broken newest file never hides it.
            cwd_probe: list[Path] = []
            if wins_by_sid:
                for w_sid in wins_by_sid:
                    if w_sid in path_by_sid:
                        cwd_probe.append(path_by_sid[w_sid][1])
            for path in ranked[:_SESS_FALLBACK]:
                if path not in cwd_probe:
                    cwd_probe.append(path)
            cwd, chosen = None, ranked[0]
            for candidate in cwd_probe:
                cwd = _head_cwd(candidate)
                if cwd:
                    chosen = candidate
                    break
            if not cwd:
                continue
            project = unmangle_project_dir(dirname, cwd)
            if not project or not os.path.isdir(project):
                continue
            real = os.path.realpath(project)
            if real != docs_real and not real.startswith(docs_real + os.sep):
                continue
            if real in seen_reals:
                continue

            matching_map: dict[int, tuple[int, str, str, bool, str]] = {}
            for win in wins_by_proj.get(real, ()):
                matching_map[win[0]] = win
            if wins_by_sid:
                for w_sid, wlist in wins_by_sid.items():
                    if w_sid in path_by_sid:
                        for win in wlist:
                            matching_map[win[0]] = win
            matching_wins = [matching_map[k] for k in sorted(matching_map)]

            title = effective_title(ranked[0], None, self._jobs_root)
            if not title and chosen != ranked[0]:
                title = effective_title(chosen, None, self._jobs_root)
            sid = chosen.name[:-len(".jsonl")]
            item_mtime = mtime

            if matching_wins:
                sort_win = matching_wins[0][0]
                is_active = any(w[3] for w in matching_wins)
                disp = next((w for w in matching_wins if w[3]), matching_wins[0])
                win_idx, win_sid, _, _, win_name = disp
                if win_sid and win_sid in path_by_sid:
                    disp_mtime, disp_path = path_by_sid[win_sid]
                    sid = win_sid
                    title = effective_title(disp_path, win_sid, self._jobs_root) or win_name or title
                    item_mtime = disp_mtime
                elif win_sid:
                    # Live window points to a session not yet written into this store; switch directly by window index.
                    sid = ""
                    title = win_name or title
                elif win_name and not title:
                    title = win_name
                item: dict[str, Any] = {
                    "rel": os.path.relpath(real, docs_real),
                    "name": os.path.basename(real),
                    "title": title or "",
                    "mtime": int(item_mtime),
                    "sid": sid,
                    "win": win_idx,
                }
                if is_active:
                    item["active"] = True
                seen_reals.add(real)
                open_rows.append((sort_win, item))
            elif len(closed_rows) < _SESS_LIMIT:
                item = {
                    "rel": os.path.relpath(real, docs_real),
                    "name": os.path.basename(real),
                    "title": title or "",
                    "mtime": int(item_mtime),
                    "sid": sid,
                }
                seen_reals.add(real)
                closed_rows.append(item)

        # Include open tmux windows whose @proj is inside docs_root even before any transcript exists.
        for proj_real, matching_wins in wins_by_proj.items():
            if proj_real in seen_reals or not os.path.isdir(proj_real):
                continue
            if proj_real != docs_real and not proj_real.startswith(docs_real + os.sep):
                continue
            sort_win = matching_wins[0][0]
            is_active = any(w[3] for w in matching_wins)
            disp = next((w for w in matching_wins if w[3]), matching_wins[0])
            win_idx, _, _, _, win_name = disp
            try:
                proj_mtime = int(os.stat(proj_real).st_mtime)
            except OSError:
                proj_mtime = 0
            item = {
                "rel": os.path.relpath(proj_real, docs_real),
                "name": os.path.basename(proj_real),
                "title": win_name or "",
                "mtime": proj_mtime,
                "sid": "",
                "win": win_idx,
            }
            if is_active:
                item["active"] = True
            seen_reals.add(proj_real)
            open_rows.append((sort_win, item))

        open_rows.sort(key=lambda pair: (pair[0], -pair[1]["mtime"]))
        closed_rows.sort(key=lambda item: -item["mtime"])
        remaining = max(0, _SESS_LIMIT - len(open_rows))
        projects = [item for _, item in open_rows] + closed_rows[:remaining]
        can_compact = bool(work_indices) and work_indices != list(range(1, len(work_indices) + 1))
        if can_compact:
            return {"projects": projects, "can_compact": True, "win_indices": work_indices}
        return {"projects": projects}

    def project_dir(self, rel: Any) -> Path:
        """Resolve a relative project directory inside docs_root (ValueError / PermissionError)."""
        if not isinstance(rel, str) or os.path.isabs(rel) or "\x00" in rel or ".." in rel.split(os.sep):
            raise ValueError("bad_project")
        try:
            target = resolve_within_root(self._config.docs_root, rel, allow_root_alias=True)
        except ValueError:
            raise PermissionError("outside_root") from None
        if not target.is_dir():
            raise ValueError("bad_project")
        return Path(os.path.realpath(target))

    def _list_code_windows(self) -> tuple[ProcessResult, list[_WindowRow]]:
        return self._query_windows(
            "#{window_index}\t#{@sid}\t#{@proj}\t#{window_name}",
            ("index", "sid", "proj", "name"),
        )

    def _open_session_window(self, project: Path, existing: set[str], sid: str | None = None) -> Reply:
        cs_bin = self._claude_select_bin()
        if cs_bin is None:
            return 503, {"ok": False, "why": ui_text("term.tmux.claude_select_missing")}
        proj = str(project)
        if unsafe_tmux_project(proj):
            return 400, {"ok": False, "why": "unsafe_project"}
        base_slug = re.sub(r"[^A-Za-z0-9_-]", "_", project.name)[:30] or "session"
        slug, seq = base_slug, 2
        while slug in existing:
            slug, seq = f"{base_slug}-{seq}", seq + 1
        new = sid is None
        command = shlex.join([cs_bin, "--enter", proj, "new"] if new else [cs_bin, "--enter", proj, "resume", sid])
        res = self._run_tmux("new-window", "-t", f"={self._code_session}:", "-n", slug,
                             "-c", _tmux_cli_literal(proj.replace("#", "##")),
                             "-P", "-F", "#{window_id}\t#{window_index}", command)
        if res.timed_out:
            return 504, {"ok": False, "why": ui_text("term.tmux.window_timeout")}
        if res.returncode != 0:
            return 502, {"ok": False, "why": _why(res)}
        wid, _, index = _text(res).partition("\n")[0].partition("\t")
        if not re.fullmatch(r"[0-9]+", index) or (wid and not re.fullmatch(r"@[0-9]+", wid)):
            return 502, {"ok": False, "why": ui_text("term.tmux.window_no_index")}
        idx = int(index)
        window_target = wid or f"={self._code_session}:{idx}"
        self._run_tmux("set-option", "-w", "-t", window_target, "@proj", _tmux_cli_literal(proj))
        if not new:
            self._run_tmux("set-option", "-w", "-t", window_target, "@sid", sid)
            run_argv([cs_bin, "--sync"], timeout=3.0, env={**os.environ, "CLAUDE_SELECT_TMUX_SOCK": self._socket})
        self._notify_windows_changed()
        return 200, {"ok": True, "mode": "started" if new else "resumed", "i": idx}

    def _session_belongs(self, path: Path, project: Path) -> bool:
        head = _head_cwd(path)
        parent = path.parent.name
        if head:
            owner = unmangle_project_dir(parent, head)
            return bool(owner) and os.path.realpath(owner) == str(project)
        encoded = mangle_project_dir(str(project))
        return parent == encoded or (len(encoded) > 200 and parent.startswith(encoded[:200] + "-"))

    def open_session(self, rel: Any, sid: Any = None, *, resume: bool = False) -> Reply:
        """Open a new session or select/resume an existing session bound to its project."""
        if resume and (not isinstance(rel, str) or not isinstance(sid, str) or not _SESSION_UUID_RE.fullmatch(sid)):
            return 400, {"ok": False, "why": "bad_params"}
        try:
            project = self.project_dir(rel)
        except PermissionError:
            return 403, {"ok": False, "why": "outside_root"}
        except (ValueError, OSError):
            return 400, {"ok": False, "why": "bad_project"}
        if resume:
            transcript = self.session_file(sid)
            if transcript is None:
                return 404, {"ok": False, "why": ui_text("term.sessions.transcript_missing")}
            if not self._session_belongs(transcript, project):
                return 400, {"ok": False, "why": "session_project_mismatch"}
        elif unsafe_tmux_project(str(project)):
            return 400, {"ok": False, "why": "unsafe_project"}
        listed, rows = self._list_code_windows()
        if listed.timed_out:
            return 504, {"ok": False, "why": ui_text("term.tmux.timeout")}
        if listed.returncode != 0:
            return (200 if resume else 502), {"ok": False, "why": _why(listed)}
        names = {w.name for w in rows}
        if not resume:
            if not project.is_dir():
                return 400, {"ok": False, "why": "bad_project"}
            return self._open_session_window(project, names)
        match_idx = next((w.index for w in rows if w.sid == sid), None)
        proj_idx = next((w.index for w in rows if not w.sid and w.proj and os.path.realpath(w.proj) == str(project)), None)
        target = match_idx if match_idx is not None else proj_idx
        if target is not None:
            step = self._run_tmux("select-window", "-t", f"={self._code_session}:{target}")
            if step.timed_out or step.returncode != 0:
                return 200, {"ok": False, "why": "timeout" if step.timed_out else _why(step)}
            self._notify_windows_changed()
            return 200, {"ok": True, "mode": "switched", "i": target}
        if unsafe_tmux_project(str(project)):
            return 400, {"ok": False, "why": "unsafe_project"}
        _, reply = self._open_session_window(project, names, sid)
        return 200, reply

    # ── systerm panel ────────────────────────────────────────────────────

    def verify_systerm_panel_request(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        remote_ip: str,
        serve_entrance: bool = False,
        now_s: float | None = None,
    ) -> tuple[str, int, float]:
        """Verify a claude-select panel request; return (action, client_pid, now) or raise PanelRejected."""
        pairs = list(headers.get_all()) if hasattr(headers, "get_all") else headers
        if not direct_loopback(
            remote_ip, pairs, serve_entrance=serve_entrance, policy=_PANEL_LOOPBACK_POLICY,
        ).allowed:
            raise PanelRejected(403, "host_gate_closed")
        try:
            key = self._systerm_key_path.read_text(encoding="ascii").strip().encode("ascii")
        except (OSError, UnicodeError):
            key = b""
        now = self._clock() if now_s is None else float(now_s)
        signature = headers.get("X-Systerm-Panel-Sig", "") or ""
        if len(key) < _PANEL_MIN_KEY_BYTES or not verify_panel_envelope(
                key, headers.get("X-Systerm-Panel-Ts", "") or "", signature, raw_body, now=now):
            raise PanelRejected(403, "signature_invalid")
        digest = hashlib.sha256(signature.encode("ascii")).hexdigest()
        with self._panel_lock:
            for seen_digest in [d for d, expires in self._panel_seen.items() if now >= expires]:
                self._panel_seen.pop(seen_digest, None)
            if digest in self._panel_seen:
                raise PanelRejected(403, "replayed")
            if len(self._panel_seen) >= _PANEL_REPLAY_CAP:
                self._panel_seen.popitem(last=False)
            self._panel_seen[digest] = now + _PANEL_REPLAY_SECONDS
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = None
        if (not isinstance(payload, dict) or set(payload) != {"action", "client_pid"}
                or payload.get("action") not in _PANEL_ACTIONS
                or type(payload.get("client_pid")) is not int or payload["client_pid"] <= 1):
            raise PanelRejected(400, "bad_request")
        return payload["action"], payload["client_pid"], now

    def panel_owner(self, client_pid: int) -> str | None:
        """Return 'main' or 'sys' when client_pid runs inside that web terminal's PTY tree."""
        roots = [(channel, root) for channel in ("main", "sys") if (root := self._session_pid(channel)) is not None]
        if not roots:
            return None
        try:
            table = _core_process_table(all_users=True) if self._runner is _run_default else _read_ps_table(self._runner)
        except RuntimeError:
            return None
        for channel, root in roots:
            if client_pid == int(root) or any(pid == client_pid for pid, _ in _core_descendants(int(root), table)):
                return channel
        return None

    def reset_systerm(self) -> dict[str, Any]:
        """Reset the independent sys PTY, then kill =shell only (never =code)."""
        reset_fn = getattr(self._terminal, "reset", None)
        if callable(reset_fn):
            reset_fn("sys")
        if not self._tmux_enabled:
            return {"ok": True}
        res = self._run_tmux("kill-session", "-t", f"={self._shell_session}")
        if res.timed_out:
            return {"ok": False, "error": "tmux_timeout"}
        if res.returncode not in (0, 1):
            return {"ok": False, "error": _why(res)}
        return {"ok": True}

    # ── paste and pane context ───────────────────────────────────────────

    def _socket_candidates(self) -> list[tuple[str, ...]]:
        """The configured socket first, then other non-probe sockets in the user's tmux directory."""
        candidates: list[tuple[str, ...]] = [("-L", self._socket)]
        base = self._tmux_tmpdir or Path(os.environ.get("TMUX_TMPDIR") or "/tmp")
        directory = base / f"tmux-{os.getuid()}"
        try:
            with os.scandir(directory) as entries:
                names = sorted(
                    entry.name for entry in entries
                    if entry.name != self._socket and not entry.name.startswith(("mp-test-", "mp-ws-probe-"))
                    and not entry.is_dir(follow_symlinks=False)
                )
        except OSError:
            return candidates
        candidates.extend(("-S", str(directory / name)) for name in names)
        return candidates

    def client_target(self, pty_pid: int) -> tuple[tuple[str, ...], str] | None:
        """Find (socket args, pane id) of the tmux client inside this PTY's process tree, by kinship."""
        match = self._client_pane(pty_pid)
        return (match[0], match[1]) if match is not None else None

    def _client_pane(self, pty_pid: int, *formats: str) -> tuple[tuple[str, ...], str, list[str]] | None:
        if not self._tmux_enabled:
            return None
        fmt = "\t".join(("#{client_pid}", "#{pane_id}", *formats))

        def find(socket_args, pids):
            res = self._run_tmux("list-clients", "-F", fmt, socket_args=socket_args)
            if res.timed_out or res.returncode != 0:
                return None
            for line in _text(res).split("\n"):
                parts = line.split("\t", len(formats) + 1)
                if (len(parts) == len(formats) + 2 and parts[0].isdigit() and int(parts[0]) in pids
                        and re.fullmatch(r"%[0-9]+", parts[1])):
                    return int(parts[0]), parts[1], parts[2:]
            return None

        pid_key = int(pty_pid)
        with self._client_pid_lock:
            cached = self._client_pid_cache.get(pid_key)
        if cached is not None:
            socket_args, cpid = cached
            if (match := find(socket_args, (cpid,))) is not None:
                return socket_args, match[1], match[2]
            with self._client_pid_lock:
                if self._client_pid_cache.get(pid_key) == cached:
                    self._client_pid_cache.pop(pid_key, None)

        kin = process_descendants(pty_pid, self._runner)
        for socket_args in self._socket_candidates():
            if (match := find(socket_args, kin)) is not None:
                cpid, pane_id, fields = match
                with self._client_pid_lock:
                    if len(self._client_pid_cache) >= 32:
                        self._client_pid_cache.clear()
                    self._client_pid_cache[pid_key] = (socket_args, cpid)
                return socket_args, pane_id, fields
        return None

    def tmux_paste(self, pty_pid: int, text: str) -> bool:
        """Paste through tmux (load-buffer from stdin + paste-buffer -p) so tmux brackets it per pane."""
        if not isinstance(text, str) or not text:
            return False
        target = self.client_target(pty_pid)
        if target is None:
            return False
        socket_args, pane = target
        loaded = self._input_runner([self._tmux_bin, *socket_args, "load-buffer", "-b", _PASTE_BUFFER, "-"],
                                    text[:_PASTE_MAX_CHARS].encode("utf-8"))
        if loaded.timed_out or loaded.returncode != 0:
            return False
        pasted = self._run_tmux("paste-buffer", "-p", "-d", "-b", _PASTE_BUFFER, "-t", pane, socket_args=socket_args)
        return not pasted.timed_out and pasted.returncode == 0

    def pane_fields(self, pty_pid: int | None, *formats: str) -> list[str]:
        """Return tmux format values for the pane shown by the web terminal ("" when unavailable)."""
        match = self._client_pane(pty_pid, *formats) if pty_pid is not None and formats else None
        return match[2] if match is not None else [""] * len(formats)

    # ── links and math ───────────────────────────────────────────────────

    def session_cwds(self, sid: str, limit: int = 8) -> list[str]:
        """Working directories recently recorded in a session transcript, newest first."""
        path = self.session_file(sid)
        if path is None:
            return []
        cwds: list[str] = []
        for line in reversed(read_tail_lines(path, max_bytes=2_000_000, max_lines=20_000)):
            if '"cwd"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            cwd = record.get("cwd") if isinstance(record, dict) else None
            if isinstance(cwd, str) and os.path.isabs(cwd) and cwd not in cwds:
                cwds.append(cwd)
                if len(cwds) >= limit:
                    break
        return cwds

    def term_link_bases(self) -> list[str]:
        """Bases for relative terminal links: session cwds, window @proj, pane directory."""
        proj, current, sid = self.pane_fields(self._session_pid("main"), "#{@proj}", "#{pane_current_path}", "#{@sid}")
        ordered: list[str] = []
        for base in [*self.session_cwds(sid), proj, current]:
            if base and os.path.isabs(base) and base not in ordered:
                ordered.append(base)
        return ordered

    def resolve_term_link(self, payload: Mapping[str, Any]) -> Reply:
        """Resolve a terminal path/URI link, or fetch an http(s) file link into the preview cache (legacy shape)."""
        if not isinstance(payload, Mapping):
            return 403, {"detail": ui_text("term.link.invalid")}
        if payload.get("url") is not None:
            blocked: set[int] = set()
            pub = getattr(self._config, "public_port", None)
            if isinstance(pub, int) and pub > 0:
                from mpworkspace.proxy import default_subport_specs

                blocked.add(pub)
                blocked.add(pub + 3)
                for spec in default_subport_specs():
                    blocked.add(pub + spec.port_offset)
                    blocked.add(pub + spec.serve_offset)
            try:
                return 200, fetch_web_link(
                    payload["url"],
                    Path(self._config.cache_dir),
                    resolver=self._egress_resolver,
                    blocked_loopback_ports=blocked,
                )
            except (ValueError, TypeError) as exc:
                return 403, {"detail": str(exc) or ui_text("term.link.generic")}
        try:
            if "path" in payload:
                found = resolve_path_link(payload["path"], self.term_link_bases(), "/")
            else:
                found = resolve_file_uri(payload.get("uri"), "/")
        except (ValueError, TypeError) as exc:
            return 403, {"detail": str(exc) or ui_text("term.link.generic")}
        return 200, split_docs_root(found, str(self._config.docs_root))

    def session_texts(
        self,
        transcript_path: Path,
        *,
        session_id: str | None = None,
        limit: int = _MATH_MAX_BLOCKS,
        max_chars: int = _MATH_MAX_CHARS,
    ) -> list[str]:
        """Recent non-sidechain assistant text blocks, oldest first, bounded by count and characters."""
        probe = stat_passive(transcript_path)
        if probe.status != "ok" or probe.is_dir or probe.size is None:
            return []
        if self._transcript_store is not None and session_id:
            recent_fn = getattr(self._transcript_store, "recent_assistant_texts", None)
            if callable(recent_fn):
                indexed = recent_fn(
                    session_id, path=transcript_path, limit=limit, max_chars=max_chars,
                )
                if isinstance(indexed, list):
                    return indexed
        lines_rev = (
            reversed(read_tail_lines(transcript_path, max_bytes=_MATH_WINDOW_BYTES, max_lines=200_000))
            if probe.size <= _MATH_WINDOW_BYTES
            else iter_tail_lines_reverse(transcript_path, max_bytes=_MATH_SCAN_MAX_BYTES)
        )
        total, keep = 0, []
        for raw in lines_rev:
            for text in reversed(_assistant_blocks(raw)):
                total += len(text)
                if total > max_chars:
                    return keep[::-1]
                keep.append(text)
                if len(keep) >= limit:
                    return keep[::-1]
        return keep[::-1]

    def term_math_source(self, transcript_path: Path | None = None, since: str = "") -> dict[str, Any]:
        """Assistant text sources for the session shown in the web terminal (or an explicit transcript).

        ``stamp`` is ``"<size>-<mtime_ns>"`` of a readable transcript (``""`` when there is none); a
        non-empty ``since`` equal to it answers ``unchanged`` from one metadata probe, without reading.
        """
        if transcript_path is None:
            (sid,) = self.pane_fields(self._session_pid("main"), "#{@sid}")
            path = self.session_file(sid)
        else:
            if Path(transcript_path).suffix.lower() != ".jsonl":
                raise ValueError("Transcript path must name a .jsonl file.")
            path, sid = Path(transcript_path), Path(transcript_path).stem
        # Same gate as session_texts; stamped before the read, so an append racing it only costs one more read.
        probe = stat_passive(path) if path is not None else None
        stamp = f"{probe.size}-{probe.mtime_ns}" if probe and probe.status == "ok" and not probe.is_dir else ""
        if since and since == stamp:
            return {"session": True, "sid": sid, "stamp": stamp, "unchanged": True, "messages": []}
        return {"session": path is not None, "sid": sid, "stamp": stamp, "unchanged": False,
                "messages": self.session_texts(path, session_id=sid) if path else []}

    def term_math_sources_all(self, known: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Batch assistant text sources for every open Claude window in =code for background preloading."""
        res, rows = self._query_windows(
            "#{window_index}\t#{window_active}\t#{window_name}\t#{@sid}\t#{@launcher}",
            ("index", "active", "name", "sid", "launcher"),
        )
        if res.timed_out or res.returncode != 0:
            return {"ok": False, "windows": []}
        known_map = known if isinstance(known, Mapping) else {}
        entries = sorted(
            ((w.index, w.active, w.sid) for w in rows if not w.launcher and w.sid),
            key=lambda item: (0 if item[1] else 1, item[0]),
        )
        seen_sids: set[str] = set()
        windows: list[dict[str, Any]] = []
        for idx, active, sid in entries:
            if sid in seen_sids:
                continue
            seen_sids.add(sid)
            if len(windows) >= _MATH_PRELOAD_MAX_WINDOWS:
                break
            path = self.session_file(sid)
            probe = stat_passive(path) if path is not None else None
            stamp = f"{probe.size}-{probe.mtime_ns}" if probe and probe.status == "ok" and not probe.is_dir else ""
            if stamp and known_map.get(sid) == stamp:
                windows.append({
                    "i": idx, "active": active, "sid": sid, "stamp": stamp,
                    "unchanged": True, "messages": [],
                })
                continue
            if path is not None and stamp:
                limit = _MATH_MAX_BLOCKS if active else _MATH_PRELOAD_BLOCKS
                max_chars = _MATH_MAX_CHARS if active else _MATH_PRELOAD_CHARS
                msgs = self.session_texts(path, session_id=sid, limit=limit, max_chars=max_chars)
                windows.append({
                    "i": idx, "active": active, "sid": sid, "stamp": stamp,
                    "unchanged": False, "partial": not active, "messages": msgs,
                })
            else:
                windows.append({
                    "i": idx, "active": active, "sid": sid, "stamp": "",
                    "unchanged": False, "partial": False, "messages": [],
                })
        return {"ok": True, "windows": windows}

    # ── real-time tmux window watcher ────────────────────────────────────

    def _watch_snapshot(self) -> dict[str, Any]:
        with self._watch_lock:
            return dict(self._last_ws_payload)

    def _windows_watch_payload(self) -> dict[str, Any]:
        _, body = self.list_windows()
        if body.get("ok"):
            return {"type": "windows", "ok": True, "ws": list(body.get("ws") or [])}
        payload: dict[str, Any] = {"type": "windows", "ok": False, "ws": []}
        if "why" in body:
            payload["why"] = body["why"]
        return payload

    def _refresh_cached_windows_snapshot(self) -> dict[str, Any]:
        payload = self._windows_watch_payload()
        key = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self._watch_lock:
            self._last_ws_payload = payload
            self._last_ws_key = key
            self._last_ws_at = time.monotonic()
        return payload

    def _terminate_watch_proc_locked(self) -> subprocess.Popen[bytes] | None:
        proc = self._watch_proc
        self._watch_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        return proc

    def _cleanup_proc(self, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            for sig, wait_s in ((proc.terminate, 0.5), (proc.kill, 0.5)):
                try:
                    sig()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=wait_s)
                    return
                except subprocess.TimeoutExpired:
                    pass
        else:
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass

    def _stop_watcher(self, *, join_timeout: float = 0.0, expected_gen: int | None = None) -> None:
        with self._watch_lock:
            if expected_gen is not None and self._watch_gen != expected_gen:
                return
            self._watch_gen += 1
            self._watch_stop.set()
            self._watch_wake.set()
            proc = self._terminate_watch_proc_locked()
            thread = self._watch_thread
            self._watch_thread = None
        if join_timeout > 0.0:
            self._cleanup_proc(proc)
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=join_timeout)
        elif proc is not None:
            threading.Thread(
                target=self._cleanup_proc,
                args=(proc,),
                name=f"mpws-tmux-watch-reap-{self._socket}",
                daemon=True,
            ).start()

    def _watch_worker(self, gen: int, stop_event: threading.Event, wake_event: threading.Event) -> None:
        cmd = [self._tmux_bin, "-L", self._socket, "wait-for", _WATCH_CHANNEL]
        env = {**os.environ, "TMUX_TMPDIR": str(self._tmux_tmpdir)} if self._tmux_tmpdir is not None else None
        backoff = _WATCH_ERROR_BACKOFF_MIN_S
        while not stop_event.is_set():
            with self._watch_lock:
                if self._watch_subs <= 0 or self._watch_gen != gen or stop_event.is_set():
                    break
                need_recovery_pub = not bool(self._last_ws_payload.get("ok"))
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                )
            except OSError:
                self.publish_windows_snapshot(expected_gen=gen)
                wake_event.wait(backoff)
                wake_event.clear()
                backoff = min(backoff * 2.0, _WATCH_ERROR_BACKOFF_MAX_S)
                continue
            with self._watch_lock:
                if stop_event.is_set() or self._watch_subs <= 0 or self._watch_gen != gen:
                    self._cleanup_proc(proc)
                    break
                self._watch_proc = proc
            if need_recovery_pub:
                snap = self.publish_windows_snapshot(expected_gen=gen)
                if snap.get("ok"):
                    backoff = _WATCH_ERROR_BACKOFF_MIN_S
            rc: int | None = None
            try:
                while not stop_event.is_set():
                    try:
                        rc = proc.wait(timeout=_WATCH_RECONCILE_S)
                        break
                    except subprocess.TimeoutExpired:
                        if stop_event.is_set() or self._watch_gen != gen:
                            break
                        self.publish_windows_snapshot(expected_gen=gen)
            finally:
                with self._watch_lock:
                    if self._watch_proc is proc:
                        self._watch_proc = None
                self._cleanup_proc(proc)
            if stop_event.is_set() or self._watch_gen != gen:
                break
            self.publish_windows_snapshot(expected_gen=gen)
            if rc != 0:
                wake_event.wait(backoff)
                wake_event.clear()
                backoff = min(backoff * 2.0, _WATCH_ERROR_BACKOFF_MAX_S)
            else:
                backoff = _WATCH_ERROR_BACKOFF_MIN_S

    def _notify_windows_changed(self) -> None:
        with self._watch_lock:
            active = self._watch_subs > 0 and self._watch_loop is not None
            gen = self._watch_gen
        if active:
            self.publish_windows_snapshot(expected_gen=gen)

    def invalidate_windows_watch(self, pool: Any | None = None) -> None:
        """Coalesce an off-loop refresh onto the active watch generation (safe to call from the serving loop)."""
        with self._watch_lock:
            if self._watch_subs <= 0 or self._watch_loop is None:
                return
            self._watch_refresh_dirty = True
            if self._watch_refresh_running:
                return
            self._watch_refresh_running = True
            loop = self._watch_loop

        async def _drain() -> None:
            while True:
                with self._watch_lock:
                    if not self._watch_refresh_dirty or self._watch_subs <= 0:
                        self._watch_refresh_dirty = False
                        self._watch_refresh_running = False
                        return
                    self._watch_refresh_dirty = False
                    gen = self._watch_gen
                try:
                    if pool is not None:
                        await pool.submit(self.publish_windows_snapshot, expected_gen=gen, timeout=5.0)
                    else:
                        await asyncio.to_thread(self.publish_windows_snapshot, expected_gen=gen)
                except Exception:
                    pass

        if not loop.is_closed():
            loop.create_task(_drain())

    def publish_windows_snapshot(self, *, force: bool = False, expected_gen: int | None = None) -> dict[str, Any]:
        """Refresh the tmux window list and publish a ``message`` watch event when it changes."""
        payload = self._windows_watch_payload()
        key = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with self._watch_lock:
            if expected_gen is not None and self._watch_gen != expected_gen:
                return payload
            changed = force or key != self._last_ws_key
            self._last_ws_payload = payload
            self._last_ws_key = key
            self._last_ws_at = time.monotonic()
            loop = self._watch_loop if self._watch_subs > 0 else None
            if payload.get("ok"):
                self._watch_wake.set()
        if changed and loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._watch_hub.publish, "message", payload)
            except RuntimeError:
                pass
        return payload

    def ensure_watch_snapshot(self) -> dict[str, Any]:
        """Refresh the cached watch snapshot if stale or empty (safe to run off the event loop)."""
        with self._watch_lock:
            stale = not self._last_ws_key or (time.monotonic() - self._last_ws_at) > _WATCH_SNAPSHOT_TTL_S
            cached = dict(self._last_ws_payload)
        if stale:
            return self._refresh_cached_windows_snapshot()
        return cached

    def subscribe_windows_watch(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        after_seq: int | None = None,
    ) -> tuple[WatchSubscription, Callable[[], None]]:
        """Subscribe to real-time tmux window updates without synchronous I/O on the serving loop."""
        with self._watch_lock:
            has_snapshot = bool(self._last_ws_key)
        if not has_snapshot:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is None:
                self.ensure_watch_snapshot()
        sub = self._watch_hub.subscribe(after_seq=after_seq)
        with self._watch_lock:
            self._watch_loop = loop
            self._watch_subs += 1
            if self._watch_subs == 1:
                self._watch_gen += 1
            gen = self._watch_gen
            if (
                self._watch_subs == 1
                and self._tmux_enabled
                and self._runner is _run_default
                and (self._watch_thread is None or not self._watch_thread.is_alive())
            ):
                stop_event = threading.Event()
                wake_event = threading.Event()
                self._watch_stop = stop_event
                self._watch_wake = wake_event
                self._watch_thread = threading.Thread(
                    target=self._watch_worker,
                    args=(gen, stop_event, wake_event),
                    name=f"mpws-tmux-watch-{self._socket}",
                    daemon=True,
                )
                self._watch_thread.start()

        released = False

        def _release() -> None:
            nonlocal released
            should_stop = False
            with self._watch_lock:
                if released:
                    return
                released = True
                if self._watch_subs > 0:
                    self._watch_subs -= 1
                if self._watch_subs == 0 and self._watch_gen == gen:
                    should_stop = True
            self._close_on_loop(loop, sub.close)
            if should_stop:
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                self._stop_watcher(join_timeout=0.0 if running_loop is not None else 0.5, expected_gen=gen)

        return sub, _release

    @staticmethod
    def _close_on_loop(loop: asyncio.AbstractEventLoop | None, fn: Callable[[], None]) -> None:
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                fn()
                return
            try:
                loop.call_soon_threadsafe(fn)
                return
            except RuntimeError:
                pass
        fn()

    def close(self) -> None:
        """Stop the tmux watcher thread and terminate any active ``tmux wait-for`` subprocess."""
        with self._watch_lock:
            self._watch_subs = 0
            loop = self._watch_loop
            self._watch_loop = None
            subs = list(self._watch_hub._subscribers)
        if subs:
            self._close_on_loop(loop, lambda: [sub.close() for sub in subs])
        self._stop_watcher(join_timeout=1.0)
