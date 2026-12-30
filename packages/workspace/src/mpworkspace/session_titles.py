"""Claude session titles for the window strip and session list (legacy precedence).

Precedence: a manual ``customTitle`` wins; otherwise the background-job name recorded in
``<claude dir>/jobs/<sid[:8]>/state.json`` overrides the ``aiTitle``. Titles are read from the
transcript tail with a progressive backward scan (256 KiB, doubling to 4 MiB steps, 16 MiB cap)
and cached by (mtime_ns, size) so polling an unchanged file costs no disk reads.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import os
from pathlib import Path
import threading

_FIRST_STEP = 256 * 1024
_MAX_STEP = 4 * 1024 * 1024
_SCAN_CAP = 16 * 1024 * 1024
_CACHE_SIZE = 512
_PLACEHOLDER_JOB_NAME = "Interrupted coding session"
type _Stamp = tuple[int, int]
type _CwdKey = tuple[str, int, int, int | None, bool]
_cache: OrderedDict[str, tuple[_Stamp, tuple[str | None, bool]]] = OrderedDict()
_cwd_cache: OrderedDict[_CwdKey, tuple[_Stamp, str | None]] = OrderedDict()
_cache_lock = threading.Lock()


def _cache_hit[K, V](cache: OrderedDict[K, tuple[_Stamp, V]], key: K, stamp: _Stamp) -> tuple[_Stamp, V] | None:
    with _cache_lock:
        hit = cache.get(key)
        if hit is not None and hit[0] == stamp:
            cache.move_to_end(key)
            return hit
    return None


def _cache_store[K, V](cache: OrderedDict[K, tuple[_Stamp, V]], key: K, stamp: _Stamp, value: V) -> None:
    with _cache_lock:
        cache[key] = (stamp, value)
        cache.move_to_end(key)
        while len(cache) > _CACHE_SIZE:
            cache.popitem(last=False)


def head_cwd(
    path: Path,
    *,
    max_lines: int = 500,
    max_bytes: int = 16 * 1024 * 1024,
    max_line_bytes: int | None = None,
    require_abs: bool = True,
) -> str | None:
    """Return the first recorded cwd within scan budgets, cached by transcript metadata."""
    try:
        info = path.stat()
    except OSError:
        return None
    key = (str(path), max_lines, max_bytes, max_line_bytes, require_abs)
    stamp = (info.st_mtime_ns, info.st_size)
    if (hit := _cache_hit(_cwd_cache, key, stamp)) is not None:
        return hit[1]
    consumed = 0
    result = None
    try:
        with path.open("rb") as handle:
            for _ in range(max_lines):
                raw = handle.readline(max_line_bytes) if max_line_bytes is not None else handle.readline()
                if not raw:
                    break
                consumed += len(raw)
                if max_line_bytes is not None and not raw.endswith(b"\n") and len(raw) >= max_line_bytes:
                    while consumed < max_bytes:
                        rest = handle.readline(max_line_bytes)
                        consumed += len(rest)
                        if not rest or rest.endswith(b"\n"):
                            break
                    if consumed >= max_bytes:
                        break
                    continue
                if consumed > max_bytes:
                    break
                if b'"cwd"' not in raw:
                    continue
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                cwd = record.get("cwd") if isinstance(record, dict) else None
                if isinstance(cwd, str) and cwd and (not require_abs or os.path.isabs(cwd)):
                    result = cwd
                    break
    except OSError:
        return None
    _cache_store(_cwd_cache, key, stamp, result)
    return result


def tail_title_pair(path: Path) -> tuple[str | None, bool]:
    """Return (title, is_custom) from the transcript tail: newest customTitle, else newest aiTitle."""
    try:
        info = os.stat(path)
    except OSError:
        return None, False
    key, stamp = str(path), (info.st_mtime_ns, info.st_size)
    if (hit := _cache_hit(_cache, key, stamp)) is not None:
        return hit[1]
    size = info.st_size
    end, step, carry = size, _FIRST_STEP, b""
    last_custom: str | None = None
    last_ai: str | None = None
    result: tuple[str | None, bool] = (None, False)
    try:
        with open(path, "rb") as handle:
            while end > 0 and size - end < _SCAN_CAP:
                start = max(0, end - min(step, _SCAN_CAP - (size - end)))
                handle.seek(start)
                lines = (handle.read(end - start) + carry).split(b"\n")
                carry, candidates = (lines[0], lines[1:]) if start > 0 else (b"", lines)
                for raw in reversed(candidates):
                    has_custom = b'"customTitle"' in raw and last_custom is None
                    has_ai = b'"aiTitle"' in raw and last_ai is None
                    if not has_custom and not has_ai:
                        continue
                    try:
                        record = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if has_custom and isinstance(record.get("customTitle"), str):
                        last_custom = record["customTitle"].strip()
                        if last_custom:
                            result = (last_custom, True)
                            break
                    if has_ai and isinstance(record.get("aiTitle"), str) and record["aiTitle"].strip():
                        last_ai = record["aiTitle"].strip()
                if result[0]:
                    break
                if last_ai and (last_custom is not None or start == 0 or size - start >= _FIRST_STEP):
                    result = (last_ai, False)
                    break
                end, step = start, min(step * 2, _MAX_STEP)
    except OSError:
        return None, False
    if not result[0]:
        result = (last_custom, True) if last_custom else ((last_ai, False) if last_ai else (None, False))
    _cache_store(_cache, key, stamp, result)
    return result


def job_title(jobs_root: Path, sid: str | None) -> str | None:
    """Return the background job's recorded name for a session, ignoring placeholder names."""
    if not sid or len(sid) < 8:
        return None
    state = jobs_root / sid[:8] / "state.json"
    try:
        record = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("sessionId") != sid:
        return None
    name = record.get("name")
    if isinstance(name, str) and name.strip() and name.strip() != _PLACEHOLDER_JOB_NAME:
        return name.strip()
    return None


def effective_title(path: Path | None, sid: str | None, jobs_root: Path) -> str:
    """Combine customTitle (highest), the job name and aiTitle; control characters become spaces."""
    title, is_custom = tail_title_pair(path) if path is not None else (None, False)
    actual_sid = sid or (path.name[:-len(".jsonl")] if path is not None else None)
    job = job_title(jobs_root, actual_sid)
    chosen = job if (job and job != title and not is_custom) else (title or "")
    return "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in chosen).strip()
