"""Explicit iCloud dataless-file materialization through thread-scoped macOS I/O policy.

Reading a dataless placeholder from a process whose materialization policy is off fails with EDEADLK.
Only dedicated worker threads switch their own policy on, so terminals and other children never
hydrate files implicitly. Subprocesses that must read placeholders (TeX, converters) are wrapped
with ``exec_argv`` so only their own process tree materializes what it reads.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import fnmatch
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import re
import stat
import sys
import threading
import time
from typing import Any

from mpcore.fs import SF_DATALESS
from mpdocuments.catalog import message

# sys/resource.h: IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS/THREAD, ..._ON.
IOPOL_TYPE, IOPOL_PROCESS, IOPOL_THREAD, IOPOL_ON = 3, 0, 1, 2

MAX_SINGLE_FILE_BYTES = 64 * 1024 * 1024
MAX_DIR_FILES = 128
MAX_DIR_BYTES = 16 * 1024 * 1024
MAX_DIR_SINGLE_BYTES = 4 * 1024 * 1024
MAX_DIR_ENTRIES = 8000
SCAN_BUDGET_S = 1.0
DEFAULT_FETCH_TIMEOUT_S = 45.0
HOOK_TOOLS = frozenset({"Read", "Grep", "Edit", "NotebookEdit"})

_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".tox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build",
    ".next", ".nuxt", ".cache", "target", "Pods", "DerivedData",
    ".Trash", ".colab-mcp-trash",
})
_SKIP_DIR_SUFFIXES = (".app", ".framework", ".xcarchive", ".xcodeproj", ".xcworkspace")
_BINARY_EXTS = frozenset({
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".eps", ".ico", ".bmp", ".tiff",
    ".mp4", ".mov", ".mkv", ".avi", ".mp3", ".wav", ".flac", ".m4a",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".dmg", ".pkg", ".iso", ".whl",
    ".so", ".dylib", ".a", ".o", ".pyc", ".pyo", ".class", ".jar", ".wasm",
    ".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".bin", ".npy", ".npz",
    ".h5", ".hdf5", ".parquet", ".feather", ".arrow", ".sqlite", ".sqlite3", ".db",
    ".docx", ".xlsx", ".pptx", ".pages", ".numbers", ".key",
    ".ttf", ".otf", ".woff", ".woff2",
})
_TYPE_GLOBS: dict[str, tuple[str, ...]] = {
    "py": ("*.py", "*.pyi"), "python": ("*.py", "*.pyi"),
    "js": ("*.js", "*.mjs", "*.cjs", "*.jsx"), "ts": ("*.ts", "*.mts", "*.cts", "*.tsx"),
    "tex": ("*.tex", "*.sty", "*.cls", "*.bib", "*.ltx", "*.dtx", "*.ins"),
    "latex": ("*.tex", "*.sty", "*.cls", "*.bib", "*.ltx"),
    "md": ("*.md", "*.markdown", "*.mdx"), "markdown": ("*.md", "*.markdown", "*.mdx"),
    "sh": ("*.sh", "*.bash", "*.zsh"), "bash": ("*.sh", "*.bash"), "zsh": ("*.zsh",),
    "rust": ("*.rs",), "rs": ("*.rs",), "go": ("*.go",), "c": ("*.c", "*.h"),
    "cpp": ("*.cpp", "*.cc", "*.cxx", "*.hpp", "*.hh", "*.hxx", "*.h"), "java": ("*.java",),
    "json": ("*.json", "*.jsonl"), "yaml": ("*.yaml", "*.yml"), "yml": ("*.yaml", "*.yml"),
    "toml": ("*.toml",), "html": ("*.html", "*.htm"), "css": ("*.css", "*.scss", "*.less"),
    "sql": ("*.sql",), "txt": ("*.txt",), "lean": ("*.lean",), "xml": ("*.xml",),
    "csv": ("*.csv", "*.tsv"), "r": ("*.r", "*.R", "*.Rmd"),
}
_SENSITIVE_EXACT_NAMES = frozenset({
    ".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "authorized_keys", "known_hosts",
    ".netrc", ".npmrc", ".pypirc",
})
_SENSITIVE_SUFFIXES = (".env", ".key", ".pem", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db")
_SENSITIVE_PREFIXES = (".env.", "id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.")
_SENSITIVE_TOKENS = ("secret", "credential", "virtual-key", "oauth_token", "password")

# Process-scope wrapper passed with -c so it never reads a (possibly dataless) script file.
_EXEC_ON = (
    "import ctypes,os,sys\n"
    "try: ctypes.CDLL(None).setiopolicy_np(3,0,2)\n"
    "except Exception: pass\n"
    "os.execvp(sys.argv[1],sys.argv[1:])"
)

try:
    _LIBC: Any = ctypes.CDLL(None, use_errno=True)
except OSError:
    _LIBC = None


def policy(scope: int) -> int | None:
    """Return the dataless materialization policy (0 default, 1 off, 2 on) for a scope, or None if unreadable."""
    try:
        return int(_LIBC.getiopolicy_np(IOPOL_TYPE, scope))
    except (AttributeError, TypeError, OSError):
        return None


def _thread_on() -> None:
    """Thread-pool initializer switching only the calling thread's materialization policy on."""
    try:
        _LIBC.setiopolicy_np(IOPOL_TYPE, IOPOL_THREAD, IOPOL_ON)
    except (AttributeError, TypeError, OSError):
        return


def is_dataless(path: str | os.PathLike[str]) -> bool:
    """Metadata-only check for an iCloud dataless placeholder (never opens the file)."""
    try:
        return bool(os.stat(path).st_flags & SF_DATALESS)
    except (OSError, AttributeError):
        return False


def fetch(path: str | os.PathLike[str]) -> tuple[float, int]:
    """Materialize one placeholder by reading one byte; must run on a thread with policy on.

    Returns (seconds, size). Raises RuntimeError when the thread policy is not on and OSError when
    iCloud cannot deliver the file or it is still dataless afterwards.
    """
    got = policy(IOPOL_THREAD)
    if got != IOPOL_ON:
        raise RuntimeError(message("icloud.thread_policy", policy=got))
    started = time.monotonic()
    try:
        with open(path, "rb") as handle:
            handle.read(1)
    except TimeoutError as exc:
        raise OSError(message("icloud.kernel_timeout", error=exc)) from exc
    elapsed = time.monotonic() - started
    st = os.stat(path)
    if getattr(st, "st_flags", 0) & SF_DATALESS:
        raise OSError(message("icloud.still_placeholder"))
    return elapsed, st.st_size


def exec_argv(argv: Sequence[str]) -> list[str]:
    """Wrap argv so that the launched process tree materializes placeholders it reads."""
    return [sys.executable, "-I", "-S", "-c", _EXEC_ON, *argv]


def is_sensitive_relative_path(rel_path: str) -> bool:
    """Return True when a root-relative path names credentials, keys, cookies, or secret databases."""
    norm = "/" + (rel_path or "").strip("/").replace("\\", "/").lower()
    parts = [part for part in norm.split("/") if part]
    if not parts:
        return False
    if ".nosync" in norm or ".ssh" in parts:
        return True
    base = parts[-1]
    if base in _SENSITIVE_EXACT_NAMES or base.endswith(_SENSITIVE_SUFFIXES):
        return True
    if any(base.startswith(prefix) for prefix in _SENSITIVE_PREFIXES) and not base.endswith(".pub"):
        return True
    if any(token in base for token in _SENSITIVE_TOKENS):
        return True
    return "/docker/settings/" in norm and base.endswith(".env")


def _expand_braces(pattern: str, limit: int = 32) -> list[str]:
    out = [pattern]
    for _ in range(4):
        nxt: list[str] = []
        changed = False
        for item in out:
            match = re.search(r"\{([^{}]+)\}", item)
            if not match:
                nxt.append(item)
                continue
            changed = True
            for alt in match.group(1).split(","):
                nxt.append(item[:match.start()] + alt + item[match.end():])
                if len(nxt) >= limit:
                    break
            if len(nxt) >= limit:
                break
        out = nxt
        if not changed or len(out) >= limit:
            break
    return out


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    out = ["^"]
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(c))
                i += 1
            else:
                body = pattern[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                elif body.startswith("^"):
                    body = "\\" + body
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def _glob_match_one(rel_posix: str, name: str, pattern: str) -> bool:
    pat = pattern.strip().lstrip("/")
    if not pat:
        return True
    if "/" not in pat:
        return fnmatch.fnmatch(name, pat)
    try:
        rx = _glob_to_regex(pat)
    except re.error:
        return False
    return rx.match(rel_posix) is not None


def matches_filter(rel_posix: str, name: str, glob_pattern: str = "", file_type: str = "") -> bool:
    """Match a file against ripgrep-style glob (with ! excludes and {a,b}) and type filters."""
    ft = (file_type or "").strip().lower()
    if ft:
        type_pats = _TYPE_GLOBS.get(ft)
        if type_pats and not any(fnmatch.fnmatch(name, tp) for tp in type_pats):
            return False
    gp = (glob_pattern or "").strip()
    if not gp:
        return True
    includes: list[str] = []
    excludes: list[str] = []
    for raw in _expand_braces(gp):
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith("!"):
            excludes.append(raw[1:])
        else:
            includes.append(raw)
    if includes and not any(_glob_match_one(rel_posix, name, p) for p in includes):
        return False
    return not (excludes and any(_glob_match_one(rel_posix, name, p) for p in excludes))


def _has_positive_filter(glob_pattern: str = "", file_type: str = "") -> bool:
    ft = (file_type or "").strip().lower()
    if ft and ft in _TYPE_GLOBS:
        return True
    gp = (glob_pattern or "").strip()
    return bool(gp) and any(raw.strip() and not raw.strip().startswith("!") for raw in _expand_braces(gp))


def _empty(**extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": True, "downloaded": 0, "bytes": 0, "seconds": 0.0, "skipped_reason": "", "files": []}
    result.update(extra)
    return result


class ICloudFetcher:
    """Owner of the thread-scoped materialization pools and every explicit placeholder download."""

    def __init__(
        self,
        *,
        fetch_fn: Callable[[str], tuple[float, int]] = fetch,
        stat_fn: Callable[[str], os.stat_result] = os.stat,
        initializer: Callable[[], None] | None = _thread_on,
        policy_fn: Callable[[int], int | None] = policy,
    ) -> None:
        self._fetch = fetch_fn
        self._stat = stat_fn
        self._initializer = initializer
        self._policy = policy_fn
        self._lock = threading.Lock()
        self._pools: dict[str, concurrent.futures.ThreadPoolExecutor] = {}

    def _pool(self, name: str) -> concurrent.futures.ThreadPoolExecutor:
        with self._lock:
            pool = self._pools.get(name)
            if pool is None:
                workers = 4 if name == "icloud" else 2
                pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix=name, initializer=self._initializer,
                )
                self._pools[name] = pool
            return pool

    def dataless(self, path: str | os.PathLike[str]) -> bool:
        """Metadata-only placeholder check through the injected stat function."""
        try:
            return bool(getattr(self._stat(os.fspath(path)), "st_flags", 0) & SF_DATALESS)
        except OSError:
            return False

    def fetch_raw_error(self, path: str | os.PathLike[str], *, timeout: float = DEFAULT_FETCH_TIMEOUT_S) -> str | None:
        """Download a placeholder before a read; returns None when readable or the raw failure reason."""
        target = os.fspath(path)
        if not self.dataless(target):
            return None
        future = self._pool("icloud").submit(self._fetch, target)
        try:
            future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return message("icloud.download_timeout", seconds=timeout)
        except (OSError, RuntimeError) as exc:
            return str(exc)
        return None

    def ensure_local(self, path: str | os.PathLike[str], *, timeout: float = DEFAULT_FETCH_TIMEOUT_S) -> str | None:
        """Download a placeholder before a read; returns None when readable or a user-facing error message."""
        raw = self.fetch_raw_error(path, timeout=timeout)
        if raw is None:
            return None
        return message("icloud.fetch_failed", reason=raw)

    def materialize_file(
        self, path: str, *, max_bytes: int = MAX_SINGLE_FILE_BYTES, timeout: float = DEFAULT_FETCH_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Materialize one regular placeholder within a size budget on the automatic pool."""
        try:
            st = self._stat(path)
        except OSError:
            return _empty()
        if not stat.S_ISREG(st.st_mode) or not (getattr(st, "st_flags", 0) & SF_DATALESS):
            return _empty()
        if max_bytes > 0 and st.st_size > max_bytes:
            return _empty(ok=False, skipped_reason="too_large", size=st.st_size, max_bytes=max_bytes)
        future = self._pool("icloud-auto").submit(self._fetch, path)
        try:
            secs, size = future.result(timeout=timeout if timeout and timeout > 0 else None)
        except concurrent.futures.TimeoutError:
            return _empty(ok=False, seconds=float(timeout), skipped_reason="timeout",
                          error=message("icloud.download_timeout", seconds=timeout))
        except (OSError, RuntimeError) as exc:
            return _empty(ok=False, skipped_reason="error", error=str(exc))
        return {"ok": True, "downloaded": 1, "bytes": size, "seconds": secs, "skipped_reason": "", "files": [path]}

    def materialize_for_tool(
        self,
        tool_name: str,
        path: str,
        *,
        glob_pattern: str = "",
        file_type: str = "",
        timeout: float = DEFAULT_FETCH_TIMEOUT_S,
        base_root: str | None = None,
        skip_rel: Callable[[str], bool] | None = is_sensitive_relative_path,
        max_dir_files: int = MAX_DIR_FILES,
        max_dir_bytes: int = MAX_DIR_BYTES,
        max_dir_single_bytes: int = MAX_DIR_SINGLE_BYTES,
        max_dir_entries: int = MAX_DIR_ENTRIES,
        scan_budget_s: float = SCAN_BUDGET_S,
    ) -> dict[str, Any]:
        """Materialize the file a Read/Grep/Edit/NotebookEdit call targets; directory Grep is budget-limited."""
        if not path:
            return _empty(over_budget=False)
        try:
            st0 = self._stat(path)
        except OSError:
            return _empty(over_budget=False)
        root_norm = os.path.realpath(base_root) if base_root else None
        target = os.path.realpath(path)

        def skipped(candidate: str) -> bool:
            if skip_rel is None or not root_norm:
                return False
            rel = os.path.relpath(candidate, root_norm).replace(os.sep, "/")
            return not rel.startswith("..") and skip_rel(rel)

        if stat.S_ISREG(st0.st_mode):
            if skipped(target):
                return _empty(over_budget=False, skipped_reason="sensitive")
            result = self.materialize_file(target, timeout=timeout)
            result.setdefault("over_budget", False)
            return result
        if not stat.S_ISDIR(st0.st_mode) or tool_name != "Grep":
            return _empty(over_budget=False)

        started = time.monotonic()
        has_filter = bool((glob_pattern or "").strip() or (file_type or "").strip())
        positive = _has_positive_filter(glob_pattern, file_type)
        targets: list[str] = []
        total_bytes = entries_seen = skipped_large = 0
        over_budget = False
        stack = [target]
        while stack and not over_budget:
            current = stack.pop()
            try:
                scanner = os.scandir(current)
            except OSError:
                continue
            with scanner:
                for entry in scanner:
                    entries_seen += 1
                    if entries_seen > max_dir_entries or (time.monotonic() - started) > scan_budget_s:
                        over_budget = True
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        est = self._stat(entry.path)
                    except OSError:
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        if entry.name in _SKIP_DIRS or entry.name.endswith(_SKIP_DIR_SUFFIXES) or skipped(entry.path):
                            continue
                        stack.append(entry.path)
                        continue
                    if not stat.S_ISREG(est.st_mode) or not (getattr(est, "st_flags", 0) & SF_DATALESS):
                        continue
                    if skipped(entry.path):
                        continue
                    rel = os.path.relpath(entry.path, target).replace(os.sep, "/")
                    if has_filter and not matches_filter(rel, entry.name, glob_pattern, file_type):
                        continue
                    if not positive and os.path.splitext(entry.name)[1].lower() in _BINARY_EXTS:
                        continue
                    if max_dir_single_bytes > 0 and est.st_size > max_dir_single_bytes:
                        skipped_large += 1
                        continue
                    targets.append(entry.path)
                    total_bytes += est.st_size
                    if len(targets) > max_dir_files or total_bytes > max_dir_bytes:
                        over_budget = True
                        break
        elapsed = time.monotonic() - started
        if over_budget:
            return _empty(seconds=elapsed, over_budget=True, skipped_reason="dir_over_budget",
                          skipped_large=skipped_large)
        if not targets:
            return _empty(seconds=elapsed, over_budget=False, skipped_large=skipped_large)

        pool = self._pool("icloud-auto")
        deadline = time.monotonic() + timeout if timeout and timeout > 0 else None
        futures = [(item, pool.submit(self._fetch, item)) for item in targets]
        downloaded = bytes_done = 0
        files: list[str] = []
        errors: list[str] = []
        timed_out = False
        for index, (item, future) in enumerate(futures):
            if timed_out:
                future.cancel()
                continue
            remaining = None if deadline is None else max(0.01, deadline - time.monotonic())
            try:
                _, size = future.result(timeout=remaining)
            except concurrent.futures.TimeoutError:
                timed_out = True
                errors.append(message("icloud.batch_timeout", seconds=timeout, done=downloaded, total=len(futures)))
                for _, rest in futures[index + 1:]:
                    rest.cancel()
                continue
            except (OSError, RuntimeError) as exc:
                errors.append(f"{os.path.basename(item)}: {exc}")
                continue
            downloaded += 1
            bytes_done += size
            files.append(item)
        return {
            "ok": not errors,
            "downloaded": downloaded,
            "bytes": bytes_done,
            "seconds": time.monotonic() - started,
            "over_budget": False,
            "skipped_reason": "timeout" if timed_out else ("error" if errors else ""),
            "skipped_large": skipped_large,
            "files": files,
            "errors": errors,
        }

    def self_check(self, *, timeout: float = 5.0) -> dict[str, Any]:
        """Report the process policy (left untouched) and the download-thread policy (expected on)."""
        thread_policy = self._pool("icloud").submit(self._policy, IOPOL_THREAD).result(timeout=timeout)
        return {
            "process_policy": self._policy(IOPOL_PROCESS),
            "thread_policy": thread_policy,
            "expected_thread_policy": IOPOL_ON,
            "ok": thread_policy == IOPOL_ON,
        }

    def close(self) -> None:
        """Shut down the materialization pools without waiting for kernel reads that may be stuck."""
        with self._lock:
            pools, self._pools = list(self._pools.values()), {}
        for pool in pools:
            pool.shutdown(wait=False, cancel_futures=True)


def format_hook_context(result: Mapping[str, Any], path: str) -> str:
    """Return a short catalog note only for over-budget, too-large, or failed materialization; empty otherwise."""
    name = os.path.basename(path.rstrip("/")) or path
    if result.get("over_budget"):
        return message("hook.over_budget", name=name, max_files=MAX_DIR_FILES, max_mb=MAX_DIR_BYTES // (1024 * 1024))
    if result.get("skipped_reason") == "too_large":
        return message("hook.too_large", name=name, size_mb=(result.get("size") or 0) / (1024 * 1024),
                       cap_mb=(result.get("max_bytes") or MAX_SINGLE_FILE_BYTES) // (1024 * 1024))
    if result.get("error"):
        return message("hook.error", name=name, error=result["error"])
    if result.get("errors"):
        return message("hook.errors", sample="; ".join(list(result["errors"])[:3]))
    return ""


def default_hook_roots(docs_root: Path) -> list[Path]:
    """Default PreToolUse roots: the documents root plus the standard Desktop and iCloud Drive folders."""
    home = Path.home()
    return [docs_root, home / "Desktop", home / "Library" / "Mobile Documents"]


def _plan_hook_target(
    tool_name: str, tool_input: Mapping[str, Any], cwd: str, roots: Sequence[Path], fetcher: ICloudFetcher,
) -> tuple[str, str] | None:
    """Resolve a hook's target path to (realpath, matched root), or None when nothing needs materializing."""
    if tool_name == "NotebookEdit":
        raw = str(tool_input.get("notebook_path") or "").strip()
    elif tool_name == "Grep":
        raw = str(tool_input.get("path") or "").strip() or cwd
    else:
        raw = str(tool_input.get("file_path") or "").strip()
    if not raw or "\x00" in raw or len(raw) > 4096:
        return None
    if raw.startswith("~"):
        raw = os.path.expanduser(raw)
    if not os.path.isabs(raw):
        if not (cwd and os.path.isabs(cwd)):
            return None
        raw = os.path.join(cwd, raw)
    target = os.path.realpath(raw)
    for root in roots:
        real_root = os.path.realpath(root)
        if target == real_root or target.startswith(real_root + os.sep):
            if os.path.isfile(target) and not fetcher.dataless(target):
                return None
            return target, real_root
    return None


def handle_pretooluse_hook(
    payload: Any, *, roots: Sequence[Path], fetcher: ICloudFetcher, timeout: float = 40.0,
) -> dict[str, Any]:
    """Claude Code PreToolUse hook: materialize the tool target; never emits a permission decision."""
    if not isinstance(payload, Mapping) or payload.get("hook_event_name") != "PreToolUse":
        return {}
    tool_name = str(payload.get("tool_name") or "")
    if tool_name not in HOOK_TOOLS:
        return {}
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), Mapping) else {}
    cwd = str(payload.get("cwd") or "").strip()
    plan = _plan_hook_target(tool_name, tool_input, cwd, roots, fetcher)
    if plan is None:
        return {}
    target, root = plan
    result = fetcher.materialize_for_tool(
        tool_name, target,
        glob_pattern=str(tool_input.get("glob") or "").strip() if tool_name == "Grep" else "",
        file_type=str(tool_input.get("type") or "").strip() if tool_name == "Grep" else "",
        timeout=timeout, base_root=root,
    )
    context = format_hook_context(result, target)
    if not context:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}}
