"""Direct-subscription CLI sessions (claude, codex, agy) bypassing gateway/proxy routing.

This module isolates direct-subscription interactive CLI launches from local gateway
routing (UCP) and workspace hooks so sessions continue working even when the gateway or
workspace service is down.
"""

from __future__ import annotations

import copy
from datetime import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from mpcore.fs import write_file_locked

from .paths import state_dir
from .settings import load_settings, render_settings
from .titles import sanitize_title


CONTINUE_LAST = "@last"
RESUME_PICKER = "@pick"
_DIRECT_RESUME_SENTINELS = frozenset({CONTINUE_LAST, RESUME_PICKER})


CLIENT_MODE_ORDER: tuple[str, ...] = ("claude-gw", "claude-direct", "codex", "agy")
CLIENT_MODES: frozenset[str] = frozenset({*CLIENT_MODE_ORDER, "tool"})
_RECORDED_CLAUDE_MODES: frozenset[str] = frozenset({"claude-gw", "claude-direct"})
_LEDGER_PROJECT_LIMIT = 200
_LEDGER_SESSION_LIMIT = 500


@dataclass(frozen=True)
class DirectAgentSpec:
    """Static launch specification for one direct-subscription CLI provider."""

    id: str
    binary: str
    window_prefix: str
    supports_claude_resume: bool = False


@dataclass(frozen=True)
class DirectSessionInfo:
    """Read-only summary of one local AGY or Codex conversation that can be resumed directly."""

    agent: str
    sid: str
    title: str
    cwd: str
    updated_at: float
    meta: str
    is_cwd_match: bool = False


DIRECT_AGENT_IDS: tuple[str, ...] = ("claude", "codex", "agy")

DIRECT_AGENTS: Mapping[str, DirectAgentSpec] = {
    "claude": DirectAgentSpec(
        id="claude",
        binary="claude",
        window_prefix="direct",
        supports_claude_resume=True,
    ),
    "codex": DirectAgentSpec(
        id="codex",
        binary="codex",
        window_prefix="codex",
        supports_claude_resume=False,
    ),
    "agy": DirectAgentSpec(
        id="agy",
        binary="agy",
        window_prefix="agy",
        supports_claude_resume=False,
    ),
}

_SAFE_SID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}\Z")

_STRIP_ENV_PREFIXES: tuple[str, ...] = (
    "ANTHROPIC_",
    "CLAUDE_CODE_",
)

_STRIP_ENV_EXACT: frozenset[str] = frozenset({
    "CLAUDECODE",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
    "CLAUDE_JOB_DIR",
    "API_TIMEOUT_MS",
    "API_FORCE_IDLE_TIMEOUT",
    "COLUMNS",
    "LINES",
})

_LOOPBACK_URL_ENV_KEYS: frozenset[str] = frozenset({
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
})

_LOOPBACK_HOSTS: frozenset[str] = frozenset({
    "127.0.0.1",
    "localhost",
    "::1",
    "0.0.0.0",
})

_DIRECT_SETTINGS_TOP_KEYS: tuple[str, ...] = (
    "permissions",
    "effortLevel",
    "theme",
    "enabledPlugins",
    "extraKnownMarketplaces",
    "disableDeepLinkRegistration",
    "enableArtifact",
    "includeCoAuthoredBy",
    "cleanupPeriodDays",
    "autoMode",
    "verbose",
    "worktree",
    "skipWorkflowUsageWarning",
    "preferredNotifChannel",
)

_GATEWAY_SETTINGS_ENV_DROP: frozenset[str] = frozenset({
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_AUTO_MODE_SERVER",
    "CLAUDE_CODE_GATEWAY_HINT_HEADERS",
    "API_FORCE_IDLE_TIMEOUT",
})

_LOCAL_SAFETY_HOOK_MARKERS: tuple[str, ...] = (
    "kill_guard.py",
    "kill_guard_hook.py",
    "mpclaude-kill-guard",
    "canvas-guard",
    "canvas_guard",
    "mpclaude-icloud-hook",
)

_GATEWAY_OR_SERVICE_HOOK_MARKERS: tuple[str, ...] = (
    "127.0.0.1",
    "localhost",
    "auto-mode-bridge",
    "yolonot",
    "explain-hook",
    "explain_hook",
    "/api/",
    "http://",
    "https://",
)

_HOMEBREW_BIN_DIR = Path("/opt/homebrew/bin")

WhichFn = Callable[[str, str | None], str | None]
RunFn = Callable[[Sequence[str], Mapping[str, str], str], int]


def is_direct_agent(agent: str) -> bool:
    """Return True when ``agent`` is a supported direct-subscription provider id."""
    return isinstance(agent, str) and agent in DIRECT_AGENTS


def is_valid_direct_sid(sid: str) -> bool:
    """Return True for empty, continue/picker sentinels, or a safe provider session id."""
    if not sid or sid in _DIRECT_RESUME_SENTINELS:
        return True
    return _SAFE_SID_RE.fullmatch(sid) is not None


def window_client_mode(tool: str, proj: str = "", sid: str = "") -> str:
    """Classify a tmux window into its canonical client/mode key."""
    tag = (tool or "").strip()
    if tag == "direct-claude":
        return "claude-direct"
    if tag == "direct-codex":
        return "codex"
    if tag == "direct-agy":
        return "agy"
    if tag:
        return "tool"
    if (proj or "").strip() or (sid or "").strip():
        return "claude-gw"
    return ""


def order_client_modes(modes: Iterable[str]) -> tuple[str, ...]:
    """Return unique known client modes in canonical display order (claude-gw, claude-direct, codex, agy)."""
    present = {m for m in modes if m in CLIENT_MODE_ORDER}
    return tuple(m for m in CLIENT_MODE_ORDER if m in present)


def launch_modes_path(env: Mapping[str, str] | None = None, *, home: Path | str | None = None) -> Path:
    """Return the persistent JSON ledger recording Claude gateway vs direct launches."""
    return state_dir(env, home=home) / "claude-select-modes.json"


def _read_launch_ledger(path: Path) -> tuple[dict[str, list[str]], dict[str, str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(raw, Mapping):
        return {}, {}
    projects: dict[str, list[str]] = {}
    raw_projects = raw.get("projects")
    if isinstance(raw_projects, Mapping):
        for cwd, modes in raw_projects.items():
            if not isinstance(cwd, str) or not cwd or not isinstance(modes, list):
                continue
            valid = [m for m in modes if isinstance(m, str) and m in _RECORDED_CLAUDE_MODES]
            if valid:
                projects[cwd] = list(dict.fromkeys(valid))
    sessions: dict[str, str] = {}
    raw_sessions = raw.get("sessions")
    if isinstance(raw_sessions, Mapping):
        for sid, mode in raw_sessions.items():
            if isinstance(sid, str) and sid and isinstance(mode, str) and mode in _RECORDED_CLAUDE_MODES:
                sessions[sid] = mode
    return projects, sessions


def load_launch_modes(
    *, home: Path | str | None = None, env: Mapping[str, str] | None = None, path: Path | None = None,
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Load recorded Claude launch modes as ({realpath_cwd: {modes...}}, {sid: mode})."""
    target = path or launch_modes_path(env, home=home)
    raw_projects, sessions = _read_launch_ledger(target)
    projects: dict[str, set[str]] = {}
    for cwd, modes in raw_projects.items():
        projects.setdefault(_norm_realpath(cwd), set()).update(modes)
    return projects, sessions


def record_launch_mode(
    mode: str,
    cwd: str,
    sid: str = "",
    *,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> None:
    """Record a Claude gateway/direct launch for ``cwd`` (and optional ``sid``), best-effort atomic."""
    if mode not in _RECORDED_CLAUDE_MODES:
        return
    norm_cwd = _norm_realpath(cwd) if cwd else ""
    clean_sid = sid if (sid and sid not in _DIRECT_RESUME_SENTINELS and _SAFE_SID_RE.fullmatch(sid)) else ""
    if not norm_cwd and not clean_sid:
        return
    target = path or launch_modes_path(env, home=home)
    projects, sessions = _read_launch_ledger(target)
    changed = False
    if norm_cwd:
        cur = projects.get(norm_cwd, [])
        if mode not in cur:
            projects[norm_cwd] = [*cur, mode]
            changed = True
        else:
            # Move touched project to the end so eviction keeps recently used projects.
            projects.pop(norm_cwd, None)
            projects[norm_cwd] = cur
    if clean_sid:
        if sessions.get(clean_sid) != mode:
            sessions.pop(clean_sid, None)
            sessions[clean_sid] = mode
            changed = True
    if not changed and target.is_file():
        return
    if len(projects) > _LEDGER_PROJECT_LIMIT:
        for stale in list(projects.keys())[:-_LEDGER_PROJECT_LIMIT]:
            projects.pop(stale, None)
    if len(sessions) > _LEDGER_SESSION_LIMIT:
        for stale in list(sessions.keys())[:-_LEDGER_SESSION_LIMIT]:
            sessions.pop(stale, None)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"projects": projects, "sessions": sessions}, ensure_ascii=False, indent=2) + "\n"
        write_file_locked(target, payload.encode("utf-8"))
    except OSError:
        pass


def _short_age(seconds: float) -> str:
    sec = max(0.0, seconds)
    if sec < 3600:
        return f"{int(sec / 60)}m"
    if sec < 86400:
        return f"{int(sec / 3600)}h"
    return f"{int(sec / 86400)}d"


def _norm_realpath(path: str) -> str:
    if not path:
        return ""
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.normpath(path)


def _file_uri_to_path(uri: str) -> str:
    if not isinstance(uri, str) or not uri:
        return ""
    if uri.startswith("file://"):
        return unquote(urlparse(uri).path)
    return uri


def _parse_iso_timestamp(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value or value.startswith("0001-01-01"):
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
    except sqlite3.Error:
        return None


def _format_direct_meta(age_s: float, *, cwd: str, is_cwd_match: bool, detail: str = "") -> str:
    parts = [f"{_short_age(age_s)} ago"]
    if detail:
        parts.append(detail)
    if not is_cwd_match and cwd:
        base = os.path.basename(cwd.rstrip("/")) or cwd
        parts.append(base)
    return " · ".join(parts)


def list_agy_sessions(
    cwd: str = "",
    *,
    home: Path | None = None,
    limit: int = 12,
    now: float | None = None,
) -> list[DirectSessionInfo]:
    """Read top-level AGY CLI conversations from local SQLite (read-only), matching ``cwd`` first."""
    user_home = home or Path.home()
    root = user_home / ".gemini" / "antigravity-cli"
    conn = _open_sqlite_ro(root / "conversation_summaries.db")
    if conn is None:
        return []

    target_real = _norm_realpath(cwd)
    last_for_cwd = ""
    last_file = root / "cache" / "last_conversations.json"
    try:
        raw_last = json.loads(last_file.read_text(encoding="utf-8"))
        if isinstance(raw_last, Mapping) and target_real:
            for key, val in raw_last.items():
                if isinstance(key, str) and isinstance(val, str) and _norm_realpath(key) == target_real:
                    last_for_cwd = val
                    break
    except (OSError, ValueError):
        pass

    current = time.time() if now is None else now
    results: list[DirectSessionInfo] = []
    try:
        rows = conn.execute(
            "SELECT conversation_id, title, step_count, last_modified_time, workspace_uris, app_data_dir "
            "FROM conversation_summaries "
            "WHERE parent_conversation_id = '' AND (app_data_dir = '' OR app_data_dir = 'antigravity-cli') "
            "ORDER BY last_modified_time DESC LIMIT ?",
            (max(limit * 4, 40),),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    for cid, title, steps, modified, raw_uris, _app_dir in rows:
        if not isinstance(cid, str) or not _SAFE_SID_RE.fullmatch(cid):
            continue
        paths: list[str] = []
        if isinstance(raw_uris, str) and raw_uris:
            try:
                parsed = json.loads(raw_uris)
                if isinstance(parsed, list):
                    paths = [p for u in parsed if (p := _file_uri_to_path(u))]
            except ValueError:
                pass
        session_cwd = paths[0] if paths else ""
        is_match = bool(
            target_real
            and (cid == last_for_cwd or any(_norm_realpath(p) == target_real for p in paths))
        )
        updated = _parse_iso_timestamp(modified)
        clean_title = sanitize_title(str(title or ""))[:80] or f"AGY {cid[:8]}"
        step_text = f"{int(steps)} 步" if isinstance(steps, int) and steps > 0 else ""
        meta = _format_direct_meta(current - updated if updated else 0.0, cwd=session_cwd, is_cwd_match=is_match,
                                   detail=step_text)
        results.append(DirectSessionInfo(
            agent="agy",
            sid=cid,
            title=clean_title,
            cwd=session_cwd,
            updated_at=updated,
            meta=meta,
            is_cwd_match=is_match,
        ))

    results.sort(key=lambda item: (not item.is_cwd_match, item.sid != last_for_cwd, -item.updated_at))
    return results[:limit]


def _newest_codex_state_db(codex_dir: Path) -> Path | None:
    if not codex_dir.is_dir():
        return None
    numbered: list[tuple[int, Path]] = []
    for entry in codex_dir.glob("state_*.sqlite"):
        suffix = entry.stem.removeprefix("state_")
        if suffix.isdigit():
            numbered.append((int(suffix), entry))
    if numbered:
        numbered.sort(reverse=True)
        return numbered[0][1]
    fallback = codex_dir / "state.sqlite"
    return fallback if fallback.is_file() else None


def list_codex_sessions(
    cwd: str = "",
    *,
    home: Path | None = None,
    limit: int = 12,
    now: float | None = None,
) -> list[DirectSessionInfo]:
    """Read non-archived Codex threads from local SQLite (read-only), matching ``cwd`` first."""
    user_home = home or Path.home()
    db_path = _newest_codex_state_db(user_home / ".codex")
    if db_path is None:
        return []
    conn = _open_sqlite_ro(db_path)
    if conn is None:
        return []

    target_real = _norm_realpath(cwd)
    current = time.time() if now is None else now
    results: list[DirectSessionInfo] = []
    try:
        rows = conn.execute(
            "SELECT id, cwd, COALESCE(NULLIF(name,''), NULLIF(title,''), preview, '') AS label, updated_at "
            "FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT ?",
            (max(limit * 4, 40),),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    for sid, session_cwd, label, updated_raw in rows:
        if not isinstance(sid, str) or not _SAFE_SID_RE.fullmatch(sid):
            continue
        cwd_str = str(session_cwd or "")
        is_match = bool(target_real and cwd_str and _norm_realpath(cwd_str) == target_real)
        updated = _parse_iso_timestamp(updated_raw)
        clean_title = sanitize_title(str(label or ""))[:80] or f"Codex {sid[:8]}"
        meta = _format_direct_meta(current - updated if updated else 0.0, cwd=cwd_str, is_cwd_match=is_match)
        results.append(DirectSessionInfo(
            agent="codex",
            sid=sid,
            title=clean_title,
            cwd=cwd_str,
            updated_at=updated,
            meta=meta,
            is_cwd_match=is_match,
        ))

    results.sort(key=lambda item: (not item.is_cwd_match, -item.updated_at))
    return results[:limit]


def list_direct_sessions(
    cwd: str = "",
    *,
    home: Path | None = None,
    limit: int = 16,
    now: float | None = None,
) -> list[DirectSessionInfo]:
    """Return recent AGY and Codex conversations (read-only), prioritizing those matching ``cwd``."""
    items = [
        *list_agy_sessions(cwd, home=home, limit=limit, now=now),
        *list_codex_sessions(cwd, home=home, limit=limit, now=now),
    ]
    items.sort(key=lambda item: (not item.is_cwd_match, -item.updated_at))
    return items[:limit]


def direct_session_title(agent: str, sid: str, *, home: Path | None = None) -> str:
    """Resolve the stored title for one concrete AGY or Codex session id, or '' when unavailable."""
    if not sid or sid in _DIRECT_RESUME_SENTINELS or not _SAFE_SID_RE.fullmatch(sid):
        return ""
    user_home = home or Path.home()
    if agent == "agy":
        conn = _open_sqlite_ro(user_home / ".gemini" / "antigravity-cli" / "conversation_summaries.db")
        if conn is None:
            return ""
        try:
            row = conn.execute(
                "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1", (sid,)
            ).fetchone()
        except sqlite3.Error:
            return ""
        finally:
            conn.close()
        return sanitize_title(str(row[0] or ""))[:80] if row and row[0] else ""
    if agent == "codex":
        db_path = _newest_codex_state_db(user_home / ".codex")
        conn = _open_sqlite_ro(db_path) if db_path is not None else None
        if conn is None:
            return ""
        try:
            row = conn.execute(
                "SELECT COALESCE(NULLIF(name,''), NULLIF(title,''), preview, '') FROM threads WHERE id = ? LIMIT 1",
                (sid,),
            ).fetchone()
        except sqlite3.Error:
            return ""
        finally:
            conn.close()
        return sanitize_title(str(row[0] or ""))[:80] if row and row[0] else ""
    return ""


def _is_loopback_url(value: str) -> bool:
    raw = value.strip()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def strip_gateway_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` stripped of gateway routing, Claude parent state, and TTY size vars."""
    cleaned: dict[str, str] = {}
    for key, value in env.items():
        if key in _STRIP_ENV_EXACT:
            continue
        if any(key.startswith(prefix) for prefix in _STRIP_ENV_PREFIXES):
            continue
        if key in _LOOPBACK_URL_ENV_KEYS and _is_loopback_url(value):
            continue
        cleaned[key] = value
    return cleaned


def _is_local_safety_hook_item(item: Any) -> bool:
    if not isinstance(item, Mapping):
        return False
    if item.get("type") != "command":
        return False
    cmd = item.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    lowered = cmd.lower()
    if any(bad in lowered for bad in _GATEWAY_OR_SERVICE_HOOK_MARKERS):
        return False
    return any(good in lowered for good in _LOCAL_SAFETY_HOOK_MARKERS)


def _filter_direct_hooks(raw_hooks: Any) -> dict[str, list[dict[str, Any]]]:
    """Keep only local pure-Python safety PreToolUse hooks; drop gateway and workspace hooks."""
    if not isinstance(raw_hooks, Mapping):
        return {}
    pre_entries = raw_hooks.get("PreToolUse")
    if not isinstance(pre_entries, list):
        return {}
    kept_groups: list[dict[str, Any]] = []
    for entry in pre_entries:
        if not isinstance(entry, Mapping):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list):
            safe_inner = [copy.deepcopy(dict(item)) for item in inner if _is_local_safety_hook_item(item)]
            if safe_inner:
                group = copy.deepcopy(dict(entry))
                group["hooks"] = safe_inner
                kept_groups.append(group)
        elif _is_local_safety_hook_item(entry):
            kept_groups.append(copy.deepcopy(dict(entry)))
    return {"PreToolUse": kept_groups} if kept_groups else {}


def build_claude_direct_settings(claude_dir: Path) -> dict[str, Any]:
    """Build a gateway-free Claude Code settings dict from ``claude_dir / 'settings.json'``."""
    try:
        src = load_settings(Path(claude_dir) / "settings.json")
    except (OSError, ValueError):
        return {}

    out: dict[str, Any] = {}
    for key in _DIRECT_SETTINGS_TOP_KEYS:
        if key in src:
            out[key] = copy.deepcopy(src[key])

    raw_env = src.get("env")
    if isinstance(raw_env, Mapping):
        filtered_env = {
            k: v
            for k, v in raw_env.items()
            if isinstance(k, str)
            and not k.startswith("ANTHROPIC_")
            and k not in _GATEWAY_SETTINGS_ENV_DROP
        }
        if filtered_env:
            out["env"] = copy.deepcopy(filtered_env)

    filtered_hooks = _filter_direct_hooks(src.get("hooks"))
    if filtered_hooks:
        out["hooks"] = filtered_hooks

    return out


def write_claude_direct_settings_file(
    claude_dir: Path,
    *,
    runtime_root: Path | None = None,
) -> Path:
    """Write filtered direct-Claude settings to a private 0o600 temp JSON file and return its path."""
    target_dir: str | None = None
    if runtime_root is not None:
        root_path = Path(runtime_root)
        root_path.mkdir(parents=True, exist_ok=True)
        target_dir = str(root_path)

    payload = render_settings(build_claude_direct_settings(claude_dir))
    fd, raw_path = tempfile.mkstemp(prefix="cs-direct-claude-", suffix=".json", dir=target_dir)
    path = Path(raw_path)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _resolve_binary(
    binary: str,
    path_env: str | None,
    which: WhichFn,
    *,
    homebrew_bin_dir: Path | None = None,
) -> str:
    if which is shutil.which:
        found = shutil.which(binary, path=path_env)
    else:
        try:
            found = which(binary, path=path_env)  # type: ignore[call-arg]
        except TypeError:
            found = which(binary, path_env)
    if found:
        return found
    fallback_dir = _HOMEBREW_BIN_DIR if homebrew_bin_dir is None else homebrew_bin_dir
    fallback = fallback_dir / binary
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise FileNotFoundError(f"{binary} not found on PATH")


def build_direct_launch(
    agent: str,
    cwd: str,
    *,
    claude_dir: Path,
    env: Mapping[str, str],
    sid: str = "",
    settings_file: Path | None = None,
    which: WhichFn = shutil.which,
) -> tuple[list[str], dict[str, str]]:
    """Build ``(argv, child_env)`` for launching a direct-subscription CLI in ``cwd``."""
    spec = DIRECT_AGENTS.get(agent)
    if spec is None:
        raise ValueError(f"Unknown direct agent: {agent!r}")

    if not is_valid_direct_sid(sid):
        raise ValueError(f"Invalid session id: {sid!r}")

    child_env = strip_gateway_env(env)
    exe = _resolve_binary(spec.binary, child_env.get("PATH"), which)

    if spec.id == "claude":
        if "TMUX" in child_env:
            child_env.setdefault("COLORTERM", "truecolor")
            child_env["CLAUDE_CODE_TMUX_TRUECOLOR"] = env.get("CLAUDE_CODE_TMUX_TRUECOLOR", "1")
        argv = [exe, "--setting-sources", "project,local"]
        if settings_file is not None:
            argv.extend(["--settings", str(settings_file)])
        if sid == CONTINUE_LAST:
            argv.append("--continue")
        elif sid == RESUME_PICKER:
            argv.append("--resume")
        elif sid:
            argv.extend(["--resume", sid])
    elif spec.id == "codex":
        if sid == CONTINUE_LAST:
            argv = [exe, "resume", "-C", cwd, "--last"]
        elif sid == RESUME_PICKER:
            argv = [exe, "resume", "-C", cwd, "--all"]
        elif sid:
            argv = [exe, "resume", "-C", cwd, sid]
        else:
            argv = [exe]
    else:
        if sid in (CONTINUE_LAST, RESUME_PICKER):
            argv = [exe, "--continue"]
        elif sid:
            argv = [exe, "--resume", sid]
        else:
            argv = [exe]

    return argv, child_env


def _run_foreground(argv: Sequence[str], env: Mapping[str, str], cwd: str) -> int:
    return subprocess.run(list(argv), env=dict(env), cwd=cwd, check=False).returncode


def run_direct_agent(
    agent: str,
    cwd: str,
    *,
    claude_dir: Path,
    env: Mapping[str, str] | None = None,
    sid: str = "",
    run: RunFn | None = None,
    which: WhichFn = shutil.which,
) -> int:
    """Launch a direct-subscription CLI, managing temporary Claude settings file cleanup."""
    if not is_direct_agent(agent):
        print(f"direct-agent: unknown agent {agent!r}", file=sys.stderr)
        return 2
    if not is_valid_direct_sid(sid):
        print(f"direct-agent: invalid session id {sid!r}", file=sys.stderr)
        return 2

    source_env = os.environ if env is None else env
    settings_file: Path | None = None
    try:
        if agent == "claude":
            settings_file = write_claude_direct_settings_file(claude_dir)
        argv, child_env = build_direct_launch(
            agent,
            cwd,
            claude_dir=claude_dir,
            env=source_env,
            sid=sid,
            settings_file=settings_file,
            which=which,
        )
        return (run or _run_foreground)(argv, child_env, cwd)
    except FileNotFoundError as exc:
        print(f"direct-agent: {exc}", file=sys.stderr)
        return 127
    except ValueError as exc:
        print(f"direct-agent: {exc}", file=sys.stderr)
        return 2
    finally:
        if settings_file is not None:
            try:
                settings_file.unlink(missing_ok=True)
            except OSError:
                pass
