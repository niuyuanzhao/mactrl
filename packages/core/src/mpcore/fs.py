"""Path containment, passive metadata inspection, locked writes, and tail reading."""

from __future__ import annotations

import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import plistlib
import shutil
import stat
import tempfile
import time
import xml.parsers.expat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from mpcore.process import ProcessResult, run_argv

SF_DATALESS = 0x40000000
WriteMode = Literal["atomic", "bind_mount_inplace", "create_exclusive"]
_WRITE_MODES = ("atomic", "bind_mount_inplace", "create_exclusive")
_XATTR = "/usr/bin/xattr"
_BRCTL = "/usr/bin/brctl"
_QUARANTINE_ATTR = "com.apple.quarantine"
_Runner = Callable[[Sequence[str]], ProcessResult]


class DigestMismatchError(ValueError):
    """Raised when on-disk bytes do not match an expected SHA-256 digest."""

    def __init__(
        self,
        message: str,
        *,
        expected_digest: str | None = None,
        actual_digest: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_digest = expected_digest
        self.actual_digest = actual_digest


class PassiveStat(BaseModel):
    """Metadata-only filesystem probe result."""

    model_config = ConfigDict(frozen=True)

    status: Literal["ok", "dataless", "missing", "symlink", "unknown"]
    size: int | None
    mtime_ns: int | None
    ino: int | None
    is_dir: bool
    flags: int
    error: str | None = None
    mode: int | None = None
    dev: int | None = None
    ctime_ns: int | None = None


class WriteReceipt(BaseModel):
    """Receipt describing a validated, durably written file."""

    model_config = ConfigDict(frozen=True)

    path: str
    digest: str
    bytes_written: int
    ino: int
    mode: WriteMode


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of bytes."""
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes.")
    return hashlib.sha256(data).hexdigest()


def _lock_path_for(target: Path) -> Path:
    return target.parent / f".{target.name}.lock"


def _fsync_dir_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM):
            raise


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        _fsync_dir_fd(fd)
    finally:
        os.close(fd)


def _write_all_fd(fd: int, data: bytes, *, error_message: str) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError(error_message)
        written += step


def _read_all_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _verify_digest_precondition(current_bytes: bytes | None, expected_digest: str | None) -> None:
    if expected_digest is None:
        return
    current_digest = None if current_bytes is None else sha256_hex(current_bytes)
    if current_digest != expected_digest:
        raise DigestMismatchError(
            "On-disk digest does not match expected precondition.",
            expected_digest=expected_digest,
            actual_digest=current_digest,
        )


def _check_digest_precondition(target: Path, expected_digest: str | None) -> None:
    if expected_digest is None:
        return
    try:
        current_bytes: bytes | None = target.read_bytes()
    except FileNotFoundError:
        current_bytes = None
    _verify_digest_precondition(current_bytes, expected_digest)


def _write_atomic(
    target: Path,
    data: bytes,
    *,
    file_mode: int | None,
) -> int:
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if file_mode is not None:
                os.fchmod(handle.fileno(), file_mode)
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_directory(parent)
    return os.lstat(target).st_ino


def _write_create_exclusive(
    target: Path,
    data: bytes,
    *,
    file_mode: int | None,
) -> int:
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    create_mode = file_mode if file_mode is not None else 0o644
    open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    fd = os.open(target, open_flags, create_mode)
    try:
        _write_all_fd(fd, data, error_message="Short write during exclusive file creation.")
        if file_mode is not None:
            os.fchmod(fd, file_mode)
        os.fsync(fd)
        st_after = os.fstat(fd)
        ino = st_after.st_ino
    except BaseException:
        try:
            os.close(fd)
        finally:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    os.close(fd)
    _fsync_directory(parent)
    return ino


def _open_inplace_fd(target: Path, create_mode: int) -> tuple[int, bool]:
    existing_flags = os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        return os.open(target, existing_flags), False
    except FileNotFoundError:
        create_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
        return os.open(target, create_flags, create_mode), True
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("bind_mount_inplace refuses symlink targets.") from exc
        raise


def _write_inplace(
    target: Path,
    data: bytes,
    *,
    file_mode: int | None,
    validate: Callable[[bytes], None] | None = None,
    expected_digest: str | None = None,
) -> int:
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    create_mode = file_mode if file_mode is not None else 0o644
    fd, created = _open_inplace_fd(target, create_mode)
    mutated = False
    prior_bytes: bytes | None = None
    try:
        st_open = os.fstat(fd)
        if not stat.S_ISREG(st_open.st_mode):
            raise ValueError("bind_mount_inplace requires a regular file target.")
        orig_dev = st_open.st_dev
        orig_ino = st_open.st_ino

        if not created:
            os.lseek(fd, 0, os.SEEK_SET)
            prior_bytes = _read_all_fd(fd)

        _verify_digest_precondition(prior_bytes, expected_digest)
        if validate is not None:
            validate(data)

        mutated = True
        os.lseek(fd, 0, os.SEEK_SET)
        _write_all_fd(fd, data, error_message="Short write during in-place update.")
        os.ftruncate(fd, len(data))
        if file_mode is not None:
            os.fchmod(fd, file_mode)
        os.fsync(fd)

        st_after = os.fstat(fd)
        if st_after.st_dev != orig_dev or st_after.st_ino != orig_ino:
            raise OSError("In-place write unexpectedly changed target inode.")
        os.lseek(fd, 0, os.SEEK_SET)
        if _read_all_fd(fd) != data:
            raise OSError("In-place readback verification failed.")
        ino = st_after.st_ino
    except BaseException as exc:
        if created:
            try:
                target.unlink(missing_ok=True)
            except OSError as unlink_exc:
                exc.add_note(f"In-place cleanup of newly created target failed: {unlink_exc}")
        elif mutated and prior_bytes is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                _write_all_fd(fd, prior_bytes, error_message="Short write during rollback.")
                os.ftruncate(fd, len(prior_bytes))
                os.fsync(fd)
            except OSError as rollback_exc:
                exc.add_note(f"In-place rollback failed: {rollback_exc}")
        raise
    finally:
        os.close(fd)

    if created:
        _fsync_directory(parent)
    return ino


def resolve_within_root(
    root: Path | str,
    rel_path: str,
    *,
    allow_root_alias: bool = False,
) -> Path:
    """Resolve a relative path beneath root while rejecting escapes and NUL bytes."""
    root_text = os.fspath(root)
    if not root_text or "\x00" in root_text:
        raise ValueError("Root path must be non-empty and contain no NUL bytes.")
    if not isinstance(rel_path, str) or "\x00" in rel_path:
        raise ValueError("Relative path must be a string without NUL bytes.")

    root_real = Path(os.path.realpath(root_text))
    if rel_path in ("", ".", "/"):
        if allow_root_alias:
            return root_real
        raise ValueError("Path resolves to root directory, which is disallowed.")

    if os.path.isabs(rel_path):
        raise ValueError("Relative path must not be absolute.")

    candidate = Path(os.path.realpath(os.path.join(root_real, rel_path)))
    try:
        candidate.relative_to(root_real)
    except ValueError as exc:
        raise ValueError("Resolved path escapes the configured root.") from exc

    if candidate == root_real and not allow_root_alias:
        raise ValueError("Path resolves to root directory, which is disallowed.")
    return candidate


def stat_passive(path: Path | str) -> PassiveStat:
    """Inspect filesystem metadata without opening or hydrating file contents."""
    path_text = os.fspath(path)
    if "\x00" in path_text:
        return PassiveStat(
            status="unknown",
            size=None,
            mtime_ns=None,
            ino=None,
            is_dir=False,
            flags=0,
            error="Path contains NUL byte.",
        )
    if path_text:
        normalized = path_text.rstrip("/")
        probe_path = normalized if normalized else "/"
    else:
        probe_path = path_text
    try:
        st = os.lstat(probe_path)
    except FileNotFoundError:
        return PassiveStat(
            status="missing",
            size=None,
            mtime_ns=None,
            ino=None,
            is_dir=False,
            flags=0,
        )
    except OSError as exc:
        return PassiveStat(
            status="unknown",
            size=None,
            mtime_ns=None,
            ino=None,
            is_dir=False,
            flags=0,
            error=str(exc),
        )

    flags = int(getattr(st, "st_flags", 0))
    is_dir = stat.S_ISDIR(st.st_mode)
    if stat.S_ISLNK(st.st_mode):
        status: Literal["ok", "dataless", "missing", "symlink", "unknown"] = "symlink"
    elif bool(flags & SF_DATALESS) or (
        stat.S_ISREG(st.st_mode) and st.st_size > 0 and getattr(st, "st_blocks", 1) == 0
    ):
        status = "dataless"
    else:
        status = "ok"

    return PassiveStat(
        status=status,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ino=st.st_ino,
        is_dir=is_dir,
        flags=flags,
        mode=st.st_mode,
        dev=getattr(st, "st_dev", None),
        ctime_ns=getattr(st, "st_ctime_ns", None),
    )


def ensure_local(
    path: Path | str,
    *,
    timeout: float = 60.0,
    poll_interval: float = 0.25,
    runner: _Runner | None = None,
    probe: Callable[[Path | str], PassiveStat] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Materialize an iCloud dataless placeholder via `brctl download` before reading it.

    Follows symlinks so a symlink pointing into iCloud hydrates its target in place.
    Returns False immediately when the resolved target is already local (or missing), True once a
    dataless placeholder has hydrated, and raises `OSError(errno.EDEADLK, ...)` on timeout.
    """
    target = Path(path)
    inspect = stat_passive if probe is None else probe
    state = inspect(target)
    if state.status == "symlink":
        try:
            resolved = Path(os.path.realpath(target))
        except OSError:
            return False
        if resolved == target:
            return False
        target = resolved
        state = inspect(target)
    if state.status != "dataless":
        return False
    run = run_argv if runner is None else runner
    if runner is None and not os.access(_BRCTL, os.X_OK):
        raise OSError(
            errno.EDEADLK,
            f"iCloud dataless placeholder cannot be materialized ({_BRCTL} not found)",
            str(target),
        )
    res = run([_BRCTL, "download", str(target)])
    if res.timed_out or res.returncode != 0:
        detail = res.stderr.decode("utf-8", errors="replace").strip() or f"brctl exit {res.returncode}"
        raise OSError(errno.EDEADLK, f"brctl download failed: {detail}", str(target))
    deadline = clock() + max(0.0, timeout)
    while True:
        state = inspect(target)
        if state.status != "dataless":
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            raise OSError(
                errno.EDEADLK,
                f"iCloud dataless placeholder did not materialize within {timeout:.1f}s",
                str(target),
            )
        sleep(min(poll_interval, remaining))



@contextmanager
def file_lock(lock_path: Path | str, *, blocking: bool = True, dir_fd: int | None = None) -> Iterator[int]:
    """Yield an exclusively locked fd, without following symlinks.

    Nonblocking contention raises BlockingIOError. If the caller explicitly
    passes the fd to a child, the lock remains held until the last copy closes.
    """
    path = Path(lock_path)
    if dir_fd is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif path.parent != Path(".") or path.name in ("", ".", "..") or os.fspath(lock_path) != path.name:
        raise ValueError("A descriptor-relative lock requires a single filename.")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Lock path must be a regular file.")
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield fd
    finally:
        os.close(fd)


def _execute_write_unlocked(
    target: Path,
    data: bytes,
    *,
    mode: WriteMode,
    file_mode: int | None,
    validate: Callable[[bytes], None] | None,
    expected_digest: str | None,
) -> int:
    if mode == "bind_mount_inplace":
        return _write_inplace(
            target,
            data,
            file_mode=file_mode,
            validate=validate,
            expected_digest=expected_digest,
        )
    if mode == "create_exclusive":
        if expected_digest is not None:
            raise ValueError("create_exclusive mode does not accept expected_digest.")
        if validate is not None:
            validate(data)
        return _write_create_exclusive(target, data, file_mode=file_mode)
    _check_digest_precondition(target, expected_digest)
    if validate is not None:
        validate(data)
    return _write_atomic(target, data, file_mode=file_mode)


def write_file_locked(
    path: Path | str,
    data: bytes,
    *,
    mode: WriteMode = "atomic",
    file_mode: int | None = None,
    validate: Callable[[bytes], None] | None = None,
    expected_digest: str | None = None,
    already_locked: bool = False,
) -> WriteReceipt:
    """Validate and durably write data under an exclusive companion file lock."""
    if mode not in _WRITE_MODES:
        raise ValueError(f"Unsupported write mode: {mode!r}")
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes.")
    target = Path(path)
    if already_locked:
        ino = _execute_write_unlocked(
            target,
            data,
            mode=mode,
            file_mode=file_mode,
            validate=validate,
            expected_digest=expected_digest,
        )
    else:
        with file_lock(_lock_path_for(target)):
            ino = _execute_write_unlocked(
                target,
                data,
                mode=mode,
                file_mode=file_mode,
                validate=validate,
                expected_digest=expected_digest,
            )
    return WriteReceipt(
        path=str(target),
        digest=sha256_hex(data),
        bytes_written=len(data),
        ino=ino,
        mode=mode,
    )


def load_json_object(
    path: Path,
    *,
    missing: Any = ...,
    on_invalid: Literal["raise", "default"] = "raise",
    default: Any = None,
) -> dict[str, Any]:
    """Read a JSON object, optionally returning explicit fallbacks for absent or malformed data."""
    if on_invalid not in ("raise", "default"):
        raise ValueError("on_invalid must be 'raise' or 'default'")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object.")
        return value
    except FileNotFoundError:
        if missing is ...:
            raise
        return missing
    except ValueError:
        if on_invalid == "raise":
            raise
        return default


def write_json_private(
    path: Path, payload: Mapping[str, Any], *, expected_digest: str | None = None,
) -> str:
    """Atomically publish a UTF-8 JSON object at mode 0600 and return its byte digest."""
    if not isinstance(payload, Mapping):
        raise TypeError("Expected a JSON object mapping.")
    data = json.dumps(dict(payload), ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8") + b"\n"
    return write_file_locked(path, data, mode="atomic", file_mode=0o600, expected_digest=expected_digest).digest


def read_tail_lines(
    path: Path | str,
    *,
    max_bytes: int = 65536,
    max_lines: int = 200,
) -> list[str]:
    """Read up to max_lines UTF-8 lines from the tail within a max_bytes window."""
    if max_bytes <= 0 or max_lines <= 0:
        return []
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        file_size = handle.tell()
        if file_size == 0:
            return []
        truncated = file_size > max_bytes
        if truncated:
            # Read one byte before the window to verify whether the window aligns on a line break.
            handle.seek(file_size - max_bytes - 1)
            prefix = handle.read(1)
            raw = handle.read(max_bytes)
            if prefix != b"\n":
                nl = raw.find(b"\n")
                if nl == -1:
                    return []
                raw = raw[nl + 1 :]
        else:
            handle.seek(0)
            raw = handle.read(file_size)

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    return lines[-max_lines:]


def iter_tail_lines_reverse(
    path: Path | str,
    *,
    max_bytes: int = 65536,
    chunk_bytes: int = 1_048_576,
    max_line_bytes: int = 32 * 1024 * 1024,
) -> Iterator[bytes]:
    """Yield complete raw lines (without CR/LF) newest-first within a trailing ``max_bytes`` window."""
    if max_bytes <= 0 or chunk_bytes <= 0 or max_line_bytes <= 0:
        return
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        file_size = handle.tell()
        if file_size == 0:
            return
        pos = file_size
        scanned = 0
        carry = b""
        dropping = False
        first_chunk = True
        while pos > 0 and scanned < max_bytes:
            step = min(chunk_bytes, pos, max_bytes - scanned)
            pos -= step
            handle.seek(pos)
            chunk = handle.read(step)
            if not chunk:
                break
            scanned += len(chunk)
            at_start = pos == 0
            at_budget = not at_start and scanned >= max_bytes
            parts = chunk.split(b"\n")
            if first_chunk:
                first_chunk = False
                if len(parts) > 1 and parts[-1] == b"":
                    parts.pop()
            if dropping:
                if len(parts) > 1:
                    dropping = False
                    parts.pop()
                else:
                    continue
            else:
                parts[-1] = parts[-1] + carry
            head = parts[0]
            for line in reversed(parts[1:]):
                if len(line) <= max_line_bytes:
                    yield line.rstrip(b"\r")
            if at_start:
                if len(head) <= max_line_bytes:
                    yield head.rstrip(b"\r")
                return
            if at_budget:
                handle.seek(pos - 1)
                if handle.read(1) == b"\n" and len(head) <= max_line_bytes:
                    yield head.rstrip(b"\r")
                return
            if len(head) > max_line_bytes:
                carry = b""
                dropping = True
            else:
                carry = head


def read_plist_dict(path: Path | str) -> dict[str, Any] | None:
    """Read an XML or binary plist file and return its top-level mapping, or None on error."""
    try:
        parsed = plistlib.loads(Path(path).read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError, xml.parsers.expat.ExpatError):
        return None
    return parsed if isinstance(parsed, dict) else None


def find_app_bundle(root: Path | str, app_name: str = "*.app", *, max_depth: int = 4) -> Path | None:
    """First directory (sorted, breadth-first, up to max_depth) whose name matches ``app_name``."""
    level = [Path(root)]
    for _ in range(max_depth):
        following: list[Path] = []
        for directory in level:
            try:
                children = sorted(child for child in directory.iterdir() if child.is_dir() and not child.is_symlink())
            except OSError:
                continue
            for child in children:
                if fnmatch.fnmatch(child.name, app_name):
                    return child
            following.extend(children)
        level = following
    return None


@dataclass(frozen=True)
class QuarantineOutcome:
    """Distinguish absence, successful removal, and observation/removal failure."""

    status: Literal["clean", "stripped", "failed"]
    detail: str = ""
    observation_failed: bool = False


def _xattr_failure(result: ProcessResult) -> str:
    if result.timed_out:
        return "xattr timed out"
    return result.stderr.decode("utf-8", errors="replace").strip() or f"xattr exit {result.returncode}"


def strip_quarantine_detailed(
    path: Path | str, *, include_bundle_contents: bool = True, runner: _Runner | None = None,
) -> QuarantineOutcome:
    """Inspect the path and optional Contents once, deleting only quarantine when found."""
    return _strip_quarantine(Path(path), include_bundle_contents, runner or run_argv, strict=True)


def _strip_quarantine(path: Path, include_contents: bool, run: _Runner, *, strict: bool) -> QuarantineOutcome:
    # Absolute argv operands cannot be parsed by xattr as flags.
    path = path.absolute()
    contents = path / "Contents"
    targets = (path, contents) if include_contents and contents.is_dir() else (path,)
    for target in targets:
        result = run([_XATTR, str(target)])
        if result.timed_out or result.returncode != 0:
            if strict:
                return QuarantineOutcome("failed", _xattr_failure(result), observation_failed=True)
            continue
        if _QUARANTINE_ATTR not in result.stdout.decode("utf-8", errors="replace").splitlines():
            continue
        result = run([_XATTR, "-dr" if include_contents else "-d", _QUARANTINE_ATTR, str(path)])
        if result.timed_out or result.returncode != 0:
            return QuarantineOutcome("failed", _xattr_failure(result))
        return QuarantineOutcome("stripped")
    return QuarantineOutcome("clean")


def strip_quarantine(target: Path | str, *, runner: _Runner | None = None) -> tuple[bool, str]:
    """Recursively delete quarantine if observed, preserving the legacy ``(ok, detail)`` result."""
    outcome = _strip_quarantine(Path(target), True, runner or run_argv, strict=False)
    return outcome.status != "failed", outcome.detail


def remove_path_safe(path: Path) -> bool:
    """Remove a symlink, directory tree, or regular file without following symlinks; True when removed."""
    if path.is_symlink():
        path.unlink()
        return True
    if path.is_dir():
        shutil.rmtree(path)
        return True
    if path.exists():
        path.unlink()
        return True
    return False

