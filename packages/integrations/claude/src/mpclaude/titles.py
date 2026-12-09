"""Claude transcript title resolution and tmux tab display-width layout.

One implementation serves the menu window-name sync, the session picker, the
TUI title column, and the background job-name follower.
"""

from __future__ import annotations

import glob
import json
import os
import re
import unicodedata
from pathlib import Path

from .settings import config_dir

TAIL_CAP = 1 << 24
TAIL_STEP = 1 << 18
CWD_MAX_LINES = 500
TAB_MIN_COLS = 4
TAB_MAX_COLS = 13
STORE_NAME_MAX = 200
INTERRUPTED_JOB_NAME = "Interrupted coding session"
UUID_JSONL = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl\Z")
_SAFE_SID = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}\Z")
_CACHE_LIMIT = 512


def _char_width(ch: str) -> int:
    """Return tmux column width: East Asian wide/full = 2, combining/control = 0, else 1."""
    if unicodedata.combining(ch) or ord(ch) < 32:
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    """Return the tmux display width of text in terminal columns."""
    return sum(_char_width(ch) for ch in text)


def _take_columns(text: str, cols: int) -> tuple[str, str]:
    """Split text into the longest prefix fitting cols columns and the remainder."""
    used = count = 0
    for ch in text:
        width = _char_width(ch)
        if used + width > cols:
            break
        used += width
        count += 1
    return text[:count], text[count:]


def _pad_columns(text: str, cols: int) -> str:
    """Right-pad text with spaces to exactly cols display columns."""
    return text + " " * max(0, cols - display_width(text))


def split_halves(name: str) -> tuple[str, str, str, str, int]:
    """Pre-split a tab label into padded two-row halves for active and inactive tabs.

    The active width K is the smallest value in [TAB_MIN_COLS, TAB_MAX_COLS] that
    shows the most characters across both rows; inactive tabs always use TAB_MIN_COLS.
    """
    best_k, best_n = TAB_MIN_COLS, -1
    for k in range(TAB_MIN_COLS, TAB_MAX_COLS + 1):
        head, rest = _take_columns(name, k)
        tail, _ = _take_columns(rest, k)
        shown = len(head) + len(tail)
        if shown > best_n:
            best_n, best_k = shown, k
    head, rest = _take_columns(name, best_k)
    tail, _ = _take_columns(rest, best_k)
    ihead, irest = _take_columns(name, TAB_MIN_COLS)
    itail, _ = _take_columns(irest, TAB_MIN_COLS)
    return (_pad_columns(head, best_k), _pad_columns(tail, best_k),
            _pad_columns(ihead, TAB_MIN_COLS), _pad_columns(itail, TAB_MIN_COLS), best_k)


def sanitize_title(text: str) -> str:
    """Replace control characters with spaces and strip surrounding whitespace."""
    return "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in text).strip()


def window_label(title: str) -> str:
    """Convert a session title into a tmux-safe window name capped at two tab rows."""
    label = sanitize_title(title.replace("#", "＃"))
    return _take_columns(label, 2 * TAB_MAX_COLS)[0]


def mangle_project_path(path: str) -> str:
    """Return Claude Code's lossy project store name for a working directory."""
    return re.sub(r"[^a-zA-Z0-9]", "-", path)


def _project_store_dirs(projects_dir: str | os.PathLike[str], cwd: str) -> list[str]:
    """Return candidate transcript store directories for cwd, including hashed long names."""
    base = os.fspath(projects_dir)
    mangled = mangle_project_path(cwd)
    if len(mangled) <= STORE_NAME_MAX:
        return [os.path.join(base, mangled)]
    return glob.glob(os.path.join(glob.escape(base), glob.escape(mangled[:STORE_NAME_MAX]) + "-*"))


def head_cwd(path: str | os.PathLike[str]) -> str | None:
    """Return the first recorded cwd within CWD_MAX_LINES transcript lines."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as handle:
            for number, line in enumerate(handle):
                if number >= CWD_MAX_LINES:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("cwd"):
                    return str(record["cwd"])
    except OSError:
        return None
    return None


def _json_field(line: bytes, key: str) -> object:
    try:
        record = json.loads(line.decode("utf-8", "ignore"))
    except ValueError:
        return None
    return record.get(key) if isinstance(record, dict) else None


def tail_title_pair(path: str | os.PathLike[str]) -> tuple[str | None, bool]:
    """Tail-read a transcript in doubling blocks for (effective title, is_custom).

    The newest non-empty customTitle wins; a cleared customTitle ("") falls back to
    the newest aiTitle. Reading stops after TAIL_CAP bytes from the end.
    """
    try:
        size = os.path.getsize(path)
        end, step, buf = size, TAIL_STEP, b""
        last_ct: str | None = None
        last_ai: str | None = None
        with open(path, "rb") as handle:
            while end > 0 and size - end < TAIL_CAP:
                start = max(0, end - step)
                handle.seek(start)
                buf = handle.read(end - start) + buf
                lines = buf.split(b"\n")
                candidates = lines[1:] if start > 0 else lines
                ai_at_front = False
                for index in range(len(candidates) - 1, -1, -1):
                    line = candidates[index]
                    if b'"customTitle"' in line and last_ct is None:
                        custom = _json_field(line, "customTitle")
                        if isinstance(custom, str):
                            last_ct = custom.strip()
                    if b'"aiTitle"' in line and last_ai is None:
                        generated = _json_field(line, "aiTitle")
                        if isinstance(generated, str) and generated.strip():
                            last_ai = generated.strip()
                            ai_at_front = index == 0 and start > 0
                    if last_ct:
                        return last_ct, True
                if last_ct == "" and last_ai:
                    return last_ai, False
                if last_ai and (last_ct is not None or not ai_at_front):
                    return last_ai, False
                end, step = start, step * 2
        if last_ct:
            return last_ct, True
        return last_ai, False
    except OSError:
        return None, False


def _safe_sid(sid: str) -> bool:
    return bool(sid) and ".." not in sid and _SAFE_SID.fullmatch(sid) is not None


class TitleResolver:
    """Resolve session titles with mtime-keyed caches.

    Precedence: non-empty customTitle > job state name (excluding the interrupted
    placeholder) > newest aiTitle > caller fallback.
    """

    def __init__(self, claude_dir: str | os.PathLike[str] | None = None) -> None:
        base = Path(claude_dir) if claude_dir else config_dir()
        self.projects_dir = str(base / "projects")
        self.jobs_dir = str(base / "jobs")
        self._path_cache: dict[str, str] = {}
        self._job_cache: dict[str, tuple[float, str | None]] = {}
        self._title_cache: dict[str, tuple[str, float, float, str]] = {}

    def find_transcript(self, sid: str) -> str:
        """Return the transcript path for sid under any project store, or an empty string."""
        if not _safe_sid(sid):
            return ""
        cached = self._path_cache.get(sid)
        if cached and os.path.isfile(cached):
            return cached
        fname = sid + ".jsonl"
        try:
            with os.scandir(self.projects_dir) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    candidate = os.path.join(entry.path, fname)
                    if os.path.isfile(candidate):
                        if len(self._path_cache) > _CACHE_LIMIT:
                            self._path_cache.clear()
                        self._path_cache[sid] = candidate
                        return candidate
        except OSError:
            return ""
        return ""

    def job_title(self, sid: str) -> tuple[str | None, float]:
        """Return (job state name, state mtime) or (None, 0.0) when no valid name exists."""
        if not _safe_sid(sid) or len(sid) < 8:
            return None, 0.0
        state_path = os.path.join(self.jobs_dir, sid[:8], "state.json")
        try:
            mtime = os.path.getmtime(state_path)
        except OSError:
            return None, 0.0
        cached = self._job_cache.get(sid)
        if cached is not None and cached[0] == mtime:
            return cached[1], (mtime if cached[1] else 0.0)
        name: str | None = None
        try:
            with open(state_path, encoding="utf-8", errors="ignore") as handle:
                state = json.load(handle)
            if isinstance(state, dict) and state.get("sessionId") == sid:
                value = state.get("name")
                if isinstance(value, str) and value.strip() and value.strip() != INTERRUPTED_JOB_NAME:
                    name = value.strip()
        except (OSError, ValueError):
            name = None
        if len(self._job_cache) > _CACHE_LIMIT:
            self._job_cache.clear()
        self._job_cache[sid] = (mtime, name)
        return name, (mtime if name else 0.0)

    def session_title(self, transcript: str, sid: str) -> tuple[str | None, bool]:
        """Return (title, is_custom) for a transcript applying job-name precedence."""
        title, is_custom = tail_title_pair(transcript)
        if is_custom and title:
            return title, True
        job_name, _ = self.job_title(sid)
        if job_name:
            return job_name, False
        return title, False

    def gate(self, sid: str) -> tuple[str, str] | None:
        """Return (transcript, change token) where the token covers transcript and job mtimes."""
        transcript = self.find_transcript(sid)
        if not transcript:
            return None
        _, job_mtime = self.job_title(sid)
        try:
            file_mtime = str(os.path.getmtime(transcript))
        except OSError:
            return None
        return transcript, (f"{file_mtime}:{job_mtime}" if job_mtime else file_mtime)

    def project_transcripts(self, cwd: str) -> list[str]:
        """Return UUID-named transcripts stored for cwd, newest first."""
        found: list[tuple[float, str]] = []
        for store in _project_store_dirs(self.projects_dir, cwd):
            try:
                names = os.listdir(store)
            except OSError:
                continue
            for name in names:
                if UUID_JSONL.fullmatch(name):
                    path = os.path.join(store, name)
                    try:
                        found.append((os.path.getmtime(path), path))
                    except OSError:
                        continue
        found.sort(reverse=True)
        return [path for _, path in found]

    def resolve(self, sid: str, fallback_name: str) -> str:
        """Return the sanitized effective title for sid, or fallback_name when none exists."""
        if not sid:
            return fallback_name
        _, job_mtime = self.job_title(sid)
        transcript = self.find_transcript(sid)
        try:
            file_mtime = os.path.getmtime(transcript) if transcript else 0.0
        except OSError:
            transcript, file_mtime = "", 0.0
        cached = self._title_cache.get(sid)
        if cached is not None and cached[:3] == (transcript, file_mtime, job_mtime):
            return cached[3] or fallback_name
        if transcript:
            title, _ = self.session_title(transcript, sid)
        else:
            title = self.job_title(sid)[0]
        resolved = sanitize_title(title or "")
        if len(self._title_cache) > _CACHE_LIMIT:
            self._title_cache.clear()
        self._title_cache[sid] = (transcript, file_mtime, job_mtime, resolved)
        return resolved or fallback_name
