"""Discovery of Claude Code session transcripts and the live session roster."""

from __future__ import annotations

import heapq
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from mpcore.scoped_fs import open_scoped_regular

SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
AGENT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,48}$")
_PROJECT_DIR_MAX = 200
_HEAD_CWD_LINES = 400
_TITLE_TAIL_BYTES = 262144
_TITLE_TAIL_CAP = 16 * 1024 * 1024
_ROSTER_FILE_MAX = 65536
_LIVE_CACHE_TTL_S = 2.0
_FILE_CACHE_MAX = 512
_INTERRUPTED_JOB_NAME = "Interrupted coding session"
_LEGACY_EXPLAIN_CWD = "explain-cwd"


def encode_project_dir(path: str | os.PathLike[str]) -> str:
    """Return the Claude Code project directory name for a working directory."""
    return re.sub(r"[^a-zA-Z0-9]", "-", os.fspath(path))[:_PROJECT_DIR_MAX]


def _real(path: str | os.PathLike[str]) -> str:
    try:
        return os.path.realpath(os.path.expanduser(os.fspath(path)))
    except OSError:
        return os.path.abspath(os.path.expanduser(os.fspath(path)))


def head_cwd(path: str | os.PathLike[str], max_lines: int = _HEAD_CWD_LINES, *, max_bytes: int = 16 * 1024 * 1024) -> str:
    """Return the first recorded working directory within the transcript head budgets, or an empty string."""
    remaining = max_bytes
    try:
        with os.fdopen(open_scoped_regular(path), "rb") as handle:
            for _ in range(max_lines):
                if remaining <= 0 or not (raw := handle.readline(remaining)):
                    break
                remaining -= len(raw)
                if not remaining and not raw.endswith(b"\n"):
                    break
                if b'"cwd"' not in raw:
                    continue
                try:
                    cwd = json.loads(raw.decode("utf-8", "replace")).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if isinstance(cwd, str) and cwd:
                    return cwd
    except (OSError, ValueError):
        return ""
    return ""


def read_job_name(jobs_root: Path, sid: str | None) -> str | None:
    """Return the verified background job name recorded under ``jobs_root/<sid[:8]>/state.json``."""
    if not sid or len(sid) < 8:
        return None
    try:
        state = json.loads((jobs_root / sid[:8] / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or state.get("sessionId") != sid:
        return None
    name = state.get("name")
    return name.strip() if isinstance(name, str) and name.strip() and name.strip() != _INTERRUPTED_JOB_NAME else None


def tail_titles(path: str | os.PathLike[str], *, max_bytes: int = _TITLE_TAIL_CAP) -> tuple[str, str]:
    """Read the most recent ``customTitle`` and ``aiTitle`` from the transcript tail."""
    last_custom, last_ai = "", ""
    try:
        with os.fdopen(open_scoped_regular(path), "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            end, step, carry = size, _TITLE_TAIL_BYTES, b""
            while end > 0 and size - end < max_bytes:
                start = max(0, end - min(step, max_bytes - (size - end)))
                handle.seek(start)
                lines = (handle.read(end - start) + carry).split(b"\n")
                carry, candidates = (lines[0], lines[1:]) if start > 0 else (b"", lines)
                for raw in reversed(candidates):
                    if b'"customTitle"' not in raw and b'"aiTitle"' not in raw:
                        continue
                    try:
                        record = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if not last_custom and isinstance(record.get("customTitle"), str) and record["customTitle"].strip():
                        last_custom = record["customTitle"].strip()
                    if not last_ai and isinstance(record.get("aiTitle"), str) and record["aiTitle"].strip():
                        last_ai = record["aiTitle"].strip()
                    if last_custom and last_ai:
                        return last_custom, last_ai
                if last_custom or last_ai:
                    break
                end, step = start, min(step * 2, 4 * 1024 * 1024)
    except (OSError, ValueError):
        return last_custom, last_ai
    return last_custom, last_ai


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SessionLocator:
    """Locate transcripts under the Claude projects root and read the live session roster.

    Project directories of excluded working directories (the explainer's own private
    CLI cwd) are never listed or returned, so readers built on this locator cannot open
    the explainer's own conversation.
    """

    def __init__(
        self,
        sessions_root: Path | str,
        claude_config_dir: Path | str | None = None,
        *,
        excluded_cwds: frozenset[str] | set[str] | tuple[str, ...] = (),
    ) -> None:
        self._sessions_root = Path(os.path.expanduser(os.fspath(sessions_root)))
        config_dir = claude_config_dir if claude_config_dir is not None else self._sessions_root.parent
        self._config_dir = Path(os.path.expanduser(os.fspath(config_dir)))
        self._excluded_cwds = frozenset(_real(p) for p in excluded_cwds)
        self._excluded_dirs = frozenset(encode_project_dir(p) for p in self._excluded_cwds)
        self._lock = threading.Lock()
        self._file_cache: dict[str, str] = {}
        self._live_cache: dict[str, dict[str, Any]] = {}
        self._live_cache_at = 0.0
        self._live_cache_mtime = -1

    @property
    def sessions_root(self) -> Path:
        """Return the Claude projects directory holding ``<project>/<sid>.jsonl``."""
        return self._sessions_root

    @property
    def config_dir(self) -> Path:
        """Return the Claude configuration directory holding ``sessions/`` and ``jobs/``."""
        return self._config_dir

    def is_excluded_cwd(self, cwd: str) -> bool:
        """Report whether a working directory belongs to an excluded (private) project."""
        if not cwd:
            return False
        actual = _real(cwd)
        return actual in self._excluded_cwds or _LEGACY_EXPLAIN_CWD in actual

    def _is_excluded_dir(self, name: str) -> bool:
        return _LEGACY_EXPLAIN_CWD in name or name[:_PROJECT_DIR_MAX] in self._excluded_dirs

    def find_session_file(self, sid: str, *, include_excluded: bool = False) -> Path | None:
        """Return ``<root>/<project>/<sid>.jsonl`` (newest when duplicated), skipping excluded projects."""
        if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid):
            return None
        with self._lock:
            cached = self._file_cache.get(sid)
        if cached and os.path.isfile(cached):
            return Path(cached)
        try:
            dirs = os.listdir(self._sessions_root)
        except OSError:
            return None
        found: list[str] = []
        internal: list[str] = []
        for name in dirs:
            candidate = os.path.join(self._sessions_root, name, sid + ".jsonl")
            if os.path.isfile(candidate):
                (internal if self._is_excluded_dir(name) else found).append(candidate)
        if not found:
            if include_excluded and internal:
                internal.sort(key=os.path.getmtime, reverse=True)
                return Path(internal[0])
            with self._lock:
                self._file_cache.pop(sid, None)
            return None
        found.sort(key=os.path.getmtime, reverse=True)
        with self._lock:
            if len(self._file_cache) >= _FILE_CACHE_MAX:
                self._file_cache.pop(next(iter(self._file_cache)))
            self._file_cache[sid] = found[0]
        return Path(found[0])

    def find_subagent_file(self, sid: str, agent_id: str) -> Path | None:
        """Return ``<project>/<sid>/subagents/agent-<id>.jsonl`` for a located parent session."""
        if not isinstance(agent_id, str) or not AGENT_ID_RE.fullmatch(agent_id):
            return None
        parent = self.find_session_file(sid)
        if parent is None:
            return None
        candidate = parent.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
        return candidate if candidate.is_file() else None

    def job_name(self, sid: str) -> str | None:
        """Return the background job name recorded for a session, if any."""
        return read_job_name(self._config_dir / "jobs", sid)

    def live_sessions_map(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """Return ``{sessionId: registration}`` for roster entries whose PID is alive (short TTL cache)."""
        roster_dir = self._config_dir / "sessions"
        try:
            dir_mtime = roster_dir.stat().st_mtime_ns
        except OSError:
            dir_mtime = -1
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._live_cache_at > 0.0
                and now - self._live_cache_at < _LIVE_CACHE_TTL_S
                and dir_mtime == self._live_cache_mtime
            ):
                return {k: dict(v) for k, v in self._live_cache.items()}
        out: dict[str, dict[str, Any]] = {}
        try:
            names = os.listdir(roster_dir)
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".json") or name.count(".") != 1:
                continue
            path = roster_dir / name
            try:
                if path.stat().st_size > _ROSTER_FILE_MAX:
                    continue
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            sid = record.get("sessionId")
            pid = record.get("pid")
            if not isinstance(sid, str) or type(pid) is not int or pid <= 0 or not _pid_alive(pid):
                continue
            previous = out.get(sid)
            if previous is None or (record.get("updatedAt") or 0) > (previous.get("updatedAt") or 0):
                out[sid] = record
        with self._lock:
            self._live_cache = {k: dict(v) for k, v in out.items()}
            self._live_cache_at = time.monotonic()
            self._live_cache_mtime = dir_mtime
        return out

    def resolve_live_session(self, sid: str) -> dict[str, Any] | None:
        """Return the live roster registration for one session, or None when offline."""
        return self.live_sessions_map().get(sid)

    def iter_session_files(self, limit: int) -> list[tuple[float, str, Path, int]]:
        """Return ``(mtime, sid, path, size)`` of the newest non-excluded transcripts using bounded top-K."""
        cap = max(1, limit)
        entries: list[tuple[float, str, Path, int]] = []
        try:
            project_dirs = os.listdir(self._sessions_root)
        except OSError:
            return []
        for name in project_dirs:
            if self._is_excluded_dir(name):
                continue
            full = self._sessions_root / name
            try:
                with os.scandir(full) as children:
                    for child in children:
                        cname = child.name
                        if not cname.endswith(".jsonl"):
                            continue
                        sid = cname[:-6]
                        if not SESSION_ID_RE.fullmatch(sid):
                            continue
                        try:
                            info = child.stat()
                        except OSError:
                            continue
                        entries.append((info.st_mtime, sid, Path(child.path), info.st_size))
            except OSError:
                continue
        if len(entries) <= cap:
            entries.sort(key=lambda item: item[0], reverse=True)
            return entries
        return heapq.nlargest(cap, entries, key=lambda item: item[0])

    def list_sessions(self, limit: int = 60) -> list[dict[str, Any]]:
        """List recent sessions with live sessions pinned first, then newest first (legacy shape)."""
        cap = max(1, min(limit, 200))
        live = self.live_sessions_map()
        candidates = self.iter_session_files(max(cap, 200) if live else cap)
        seen_sids: set[str] = set()
        selected: list[tuple[float, str, Path, int]] = []
        offline_count = 0
        for item in candidates:
            _, sid, _, _ = item
            if sid in live:
                seen_sids.add(sid)
                selected.append(item)
            elif offline_count < cap:
                seen_sids.add(sid)
                selected.append(item)
                offline_count += 1
        # Ensure live sessions older than the top 200 files are still surfaced.
        for sid in live:
            if sid in seen_sids:
                continue
            path = self.find_session_file(sid)
            if path is None:
                continue
            try:
                info = path.stat()
            except OSError:
                continue
            selected.append((info.st_mtime, sid, path, info.st_size))
            seen_sids.add(sid)
        out: list[dict[str, Any]] = []
        for mtime, sid, path, size in selected:
            cwd = head_cwd(path)
            if self.is_excluded_cwd(cwd):
                continue
            custom_title, ai_title = tail_titles(path)
            title = custom_title or self.job_name(sid) or ai_title or (os.path.basename(cwd) if cwd else sid[:8])
            registration = live.get(sid) or {}
            out.append({
                "sid": sid,
                "title": title,
                "project_cwd": cwd,
                "project_name": os.path.basename(cwd) if cwd else "",
                "size": size,
                "mtime": mtime,
                "live": bool(registration),
                "status": registration.get("status") or "offline",
                "pid": registration.get("pid"),
            })
        out.sort(key=lambda item: (not item["live"], -(item["mtime"] or 0.0)))
        live_count = sum(1 for item in out if item["live"])
        return out[: max(cap, live_count)]
