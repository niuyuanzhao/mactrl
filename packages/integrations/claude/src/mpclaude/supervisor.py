"""Release pinning, leases, pruning and executable attestation for Claude Code binaries.

A pinned release is an immutable private copy of an installed Claude binary under
``<root>/versions/<version>-<digest16>/claude``; workers started from it survive a
package-manager cleanup of the installed path. Readers hold a shared ``flock`` on the
release inode (a pin or a lease); deletion takes the exclusive lock without waiting,
so a pinned or leased release is never removed.
"""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from mpcore.fs import _lock_path_for, file_lock
from mpcore.process import ProcessResult, run_argv

_RELEASE_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
RELEASE_NAME = "claude"


class ReleaseError(RuntimeError):
    """A pinned release could not be created or verified; the message is a stable reason code."""


@dataclass(frozen=True)
class PinnedRelease:
    """An immutable private copy of a release and the facts it was verified against."""

    binary: Path
    version: str
    digest: str


@contextmanager
def _release_barrier(
    path: Path, mode: int, *, expected: os.stat_result | None = None,
) -> Iterator[BinaryIO]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("Release must be a regular file.")
        if expected is not None and not os.path.samestat(expected, opened):
            raise RuntimeError("Release changed before acquiring its inode barrier.")
        fcntl.flock(handle, mode)
        if not os.path.samestat(opened, path.lstat()):
            raise RuntimeError("Release changed while acquiring its inode barrier.")
        yield handle


def delete_release(release: Path | str) -> None:
    """Remove an unpinned release inode or raise BlockingIOError without deleting it."""
    path = Path(release)
    target = path.lstat()
    # Release publishers must use the core locked writer for this path.
    with file_lock(_lock_path_for(path)):
        with _release_barrier(path, fcntl.LOCK_EX | fcntl.LOCK_NB, expected=target):
            os.unlink(path)


def lease(release: Path | str) -> ExitStack | None:
    """Hold a shared pin on a release until the returned stack is closed.

    For a process that keeps shelling out to a pinned copy while no process executes
    it. Returns None when the release is absent (nothing left to hold); a release
    replaced while the lock is taken is retried once.
    """
    for _ in range(2):
        stack = ExitStack()
        try:
            stack.enter_context(_release_barrier(Path(release), fcntl.LOCK_SH))
        except (OSError, ValueError):
            stack.close()
            return None
        except RuntimeError:
            stack.close()
            continue
        return stack
    return None


def _try_clone_fd(src_fd: int, staged: Path) -> bool:
    """Create a same-volume APFS copy-on-write clone of ``src_fd`` at absent ``staged`` on macOS."""
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        clone_fn = libc.fclonefileat
        clone_fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        clone_fn.restype = ctypes.c_int
    except (OSError, AttributeError):
        return False
    dir_fd = os.open(staged.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return clone_fn(src_fd, dir_fd, os.fsencode(staged.name), 0) == 0
    finally:
        os.close(dir_fd)


def _publish_release_file(source: BinaryIO, target: Path, digest: str) -> None:
    """Publish ``source`` into ``target`` (0700) via APFS COW clone when possible, else streaming copy."""
    staged = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    try:
        cloned = _try_clone_fd(source.fileno(), staged)
        if not cloned:
            source.seek(0)
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
            with os.fdopen(fd, "wb") as dst:
                shutil.copyfileobj(source, dst)
                dst.flush()
                os.fsync(dst.fileno())
        with staged.open("rb") as verify:
            if hashlib.file_digest(verify, "sha256").hexdigest() != digest:
                raise ReleaseError("pinned_binary_changed")
            os.fchmod(verify.fileno(), 0o700)
            if cloned:
                os.fsync(verify.fileno())
        os.replace(staged, target)
        dir_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            staged.unlink()
        except OSError:
            pass
        raise


def pin_release(source: Path | str, root: Path | str, *, version_of: Callable[[Path], str]) -> PinnedRelease:
    """Clone or copy a release into ``root/versions`` once and verify the copy reports the same version.

    Uses APFS copy-on-write cloning on macOS when possible so pinned copies share physical blocks
    with the installed binary while keeping an independent inode; falls back to streaming copy.
    ``version_of`` runs the release's own version probe. An existing copy is reused
    only when its bytes still match; nothing is pruned here because an older copy can
    still own a running process.
    """
    path = Path(source).resolve()
    version = version_of(path)
    if not _RELEASE_VERSION_RE.fullmatch(version):
        raise ReleaseError("version_unrecognized")
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        directory = Path(root) / "versions" / f"{version}-{digest[:16]}"
        target = directory / RELEASE_NAME
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(_lock_path_for(target)):
            if target.is_symlink():
                raise ReleaseError("pinned_binary_changed")
            if target.exists():
                with _release_barrier(target, fcntl.LOCK_SH) as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() != digest:
                        raise ReleaseError("pinned_binary_changed")
            else:
                _publish_release_file(handle, target, digest)
    if version_of(target) != version:
        raise ReleaseError("pinned_version_mismatch")
    return PinnedRelease(binary=target, version=version, digest=digest)


def prune_releases(versions: Path | str, keep: Collection[str]) -> list[str]:
    """Delete pinned release directories whose binary is neither kept nor leased.

    ``keep`` holds resolved binary paths still in use (the current release and every
    executable a live process runs). A leased release is skipped; an interrupted copy
    without a binary is removed. Returns the removed directory names in sorted order.
    """
    base = Path(versions)
    if not base.is_dir():
        return []
    removed: list[str] = []
    for directory in sorted(base.iterdir()):
        binary = directory / RELEASE_NAME
        if not directory.is_dir() or directory.is_symlink() or binary.is_symlink():
            continue
        if binary.exists():
            if str(binary.resolve()) in keep:
                continue
            try:
                delete_release(binary)
            except BlockingIOError:
                continue
        shutil.rmtree(directory)
        removed.append(directory.name)
    return removed


class ReleaseLease:
    """Pinned copy plus a held lease for a long-running consumer of an installed release.

    ``acquire`` pins the release currently installed at ``source`` (``root/versions/
    <version>-<sha256[:16]>/claude``, copy verified by SHA-256 and by the copy's own version
    probe) and holds a shared lease on it, so pruning and package cleanup never remove the
    binary the consumer runs. ``source_upgraded`` compares the installed bytes with the pinned
    digest (recomputed only when size, mtime or inode change) so the consumer can recycle
    onto the new release between turns. A failed ``acquire`` keeps the previous lease.
    """

    def __init__(self, source: Path | str, root: Path | str, *, version_of: Callable[[Path], str]) -> None:
        self._source = Path(source)
        self._root = Path(root)
        self._version_of = version_of
        self._current: PinnedRelease | None = None
        self._held: ExitStack | None = None
        self._digests: dict[str, tuple[tuple[int, int, int], str]] = {}

    @property
    def current(self) -> PinnedRelease | None:
        """The pinned release being held, or None before the first acquire."""
        return self._current

    def _digest(self, path: Path) -> str:
        st = path.stat()
        key = (st.st_size, st.st_mtime_ns, st.st_ino)
        cached = self._digests.get(str(path))
        if cached is not None and cached[0] == key:
            return cached[1]
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        self._digests[str(path)] = (key, digest)
        return digest

    def acquire(self) -> PinnedRelease:
        """Pin the installed release, lease the copy, then drop the previous lease."""
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        release = pin_release(self._source, self._root, version_of=self._version_of)
        held = lease(release.binary)
        if held is None:
            raise ReleaseError("pinned_binary_vanished")
        previous, self._held, self._current = self._held, held, release
        if previous is not None:
            previous.close()
        return release

    def source_upgraded(self) -> bool:
        """Whether the installed release differs from the pinned one (False before acquire or when absent)."""
        if self._current is None:
            return False
        try:
            source = self._source.resolve()
            return source.is_file() and self._digest(source) != self._current.digest
        except OSError:
            return False

    def release(self) -> None:
        """Drop the lease; the pinned copy becomes prunable."""
        held, self._held, self._current = self._held, None, None
        if held is not None:
            held.close()


class SessionSupervisor:
    """Coordinate release readers and deletion; execute only attested release bytes."""

    def __init__(
        self, attestations: Mapping[str, str], *, runner: Callable[[Sequence[str]], ProcessResult] = run_argv,
    ) -> None:
        self._versions: dict[str, str] = {}
        for version, digest in attestations.items():
            if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.\-]+)?", version):
                raise ValueError("Invalid attested release version.")
            if not re.fullmatch(r"[a-f0-9]{64}", digest) or digest in self._versions:
                raise ValueError("Release attestations require unique lowercase SHA-256 digests.")
            self._versions[digest] = version
        self._runner = runner

    @contextmanager
    def pin(self, release: Path | str) -> Iterator[BinaryIO]:
        """Hold a shared barrier on a release until the reader exits."""
        with _release_barrier(Path(release), fcntl.LOCK_SH) as handle:
            yield handle

    def delete(self, release: Path | str) -> None:
        """Remove an unpinned inode or raise BlockingIOError without deleting it."""
        delete_release(release)

    def check_version(self, release: Path | str) -> str:
        """Check the trusted digest before invoking a private copy of the release."""
        path = Path(release).absolute()
        with self.pin(path) as handle:
            identity = os.fstat(handle.fileno())
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            expected = self._versions.get(digest)
            if expected is None:
                raise PermissionError("Release binary has no trusted attestation.")
            current = path.lstat()
            if not os.path.samestat(identity, current) or identity.st_ctime_ns != current.st_ctime_ns:
                raise PermissionError("Attested release path changed before the version probe.")
            with tempfile.TemporaryDirectory(prefix="mpclaude-release-") as directory:
                os.chmod(directory, 0o700)
                staged_path = Path(directory) / "release"
                with staged_path.open("x+b") as staged:
                    handle.seek(0)
                    shutil.copyfileobj(handle, staged)
                    staged.seek(0)
                    if hashlib.file_digest(staged, "sha256").hexdigest() != digest:
                        raise PermissionError("Staged release does not match its attestation.")
                    os.fchmod(staged.fileno(), 0o700)
                observed = self._runner([str(staged_path), "--version"])
            try:
                current = path.lstat()
            except FileNotFoundError:
                raise PermissionError("Attested release changed during the version probe.") from None
            if (not os.path.samestat(identity, current)
                    or identity.st_ctime_ns != os.fstat(handle.fileno()).st_ctime_ns):
                raise PermissionError("Attested release changed during the version probe.")
            version = observed.stdout.decode(errors="replace").strip().split(maxsplit=1)
            if observed.timed_out or observed.returncode != 0 or not version or version[0] != expected:
                raise PermissionError("Release version does not match its attestation.")
            return expected
