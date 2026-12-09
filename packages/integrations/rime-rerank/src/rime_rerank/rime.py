"""Conditional, verified Rime asset downloads and the macctl ``rime`` phase entry point."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import fcntl
from hashlib import file_digest, sha256
import os
from pathlib import Path
import re
from secrets import token_hex
import stat
from typing import Any, Literal
from urllib.parse import quote

import httpx

from mpcore.http_guard import EgressPolicy, ResolverFn, create_pinned_transport, resolve_egress_url

_HTTPS = EgressPolicy(allowed_schemes=frozenset({"https"}))
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
# RFC 9110 entity-tag, restricted to the ASCII subset of etagc.
_ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]*"')
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_EMPTY_SHA256 = sha256(b"").hexdigest()


def _valid_etag(value: str | None) -> str | None:
    return value if isinstance(value, str) and _ETAG.fullmatch(value) else None


@contextmanager
def _pinned_asset(root: Path, relative_path: str) -> Iterator[tuple[int, str]]:
    if not isinstance(relative_path, str) or "\x00" in relative_path:
        raise ValueError("Asset path must be relative and contain no NUL bytes.")
    parts = relative_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("Asset path must contain only nonempty relative components without traversal.")

    root = Path(root)
    root_parts = root.parts[1:] if root.anchor else root.parts
    if ".." in root_parts:
        raise ValueError("Asset root must not contain parent traversal.")
    fd = os.open(root.anchor or ".", _DIR_FLAGS)
    try:
        for part in (*root_parts, *parts[:-1]):
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("Asset directory components must be real directories, not symlinks.") from exc
                raise
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _asset_digest(parent_fd: int, name: str) -> str | None:
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("Asset path escapes the no-symlink boundary.") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Asset must be a regular file.")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return file_digest(handle, "sha256").hexdigest()
    finally:
        os.close(fd)


def _asset_matches(parent_fd: int, name: str, expected: str | None) -> bool:
    try:
        return _asset_digest(parent_fd, name) == expected
    except ValueError:
        return False


class _Staged:
    """Same-directory temp file that receives the download; removed unless published."""

    def __init__(self, parent_fd: int) -> None:
        self._parent_fd = parent_fd
        self.name = f".rime-{token_hex(16)}.tmp"
        self._fd: int | None = os.open(
            self.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
        self.size = 0
        self._hash = sha256()
        self.published = False

    def write(self, chunk: bytes) -> None:
        view = memoryview(chunk)
        while view:
            written = os.write(self._fd, view)
            view = view[written:]
        self._hash.update(chunk)
        self.size += len(chunk)

    def digest(self) -> str:
        return self._hash.hexdigest()

    def finish(self) -> None:
        os.fsync(self._fd)
        os.fchmod(self._fd, 0o644)
        os.close(self._fd)
        self._fd = None

    def discard(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if not self.published:
            try:
                os.unlink(self.name, dir_fd=self._parent_fd)
            except FileNotFoundError:
                pass


def _publish(parent_fd: int, name: str, staged: _Staged, previous_digest: str | None) -> bool:
    lock_fd = os.open(
        f".{name}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ValueError("Asset lock must be a regular file.")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if not _asset_matches(parent_fd, name, previous_digest):
            return False
        os.replace(staged.name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        staged.published = True
        os.fsync(parent_fd)
        return True
    finally:
        os.close(lock_fd)


class _Rejected(Exception):
    """A download outcome that maps to a rejected AssetUpdateResult; ``args[0]`` is the reason."""


@contextmanager
def _guarded_get(
    url: str, headers: dict[str, str], *, transport: httpx.BaseTransport | None, resolver: ResolverFn | None,
    max_redirects: int, timeout: float,
) -> Iterator[httpx.Response]:
    """GET over a transport pinned to egress-approved addresses, re-approving every redirect hop."""
    current = url
    for hop in range(max_redirects + 1):
        approved = resolve_egress_url(current, policy=_HTTPS, resolver=resolver)
        if not approved.allowed:
            if hop == 0:
                raise ValueError("Asset URL rejected by the HTTPS egress policy.")
            raise _Rejected("redirect_rejected")
        active = transport if transport is not None else create_pinned_transport(approved)
        with httpx.Client(transport=active, trust_env=False, timeout=timeout) as client:
            with client.stream("GET", approved.url, headers=headers, follow_redirects=False) as response:
                if response.status_code in _REDIRECTS and max_redirects:
                    location = response.headers.get("location")
                    if not location or hop == max_redirects:
                        raise _Rejected("redirect_limit")
                    current = str(httpx.URL(approved.url).join(location))
                    continue
                yield response
                return
    raise _Rejected("redirect_limit")


def _body_chunks(response: httpx.Response, injected: bool) -> Iterator[bytes]:
    # Injected transports can return a response with an already buffered body.
    if injected and response.is_stream_consumed:
        yield response.content
    else:
        yield from response.iter_raw()


@dataclass(frozen=True)
class AssetUpdateResult:
    """Outcome; ``sha256`` is the digest of the active bytes when the asset is current."""

    status: Literal["updated", "not_modified", "rejected"]
    etag: str | None
    reason: str | None = None
    sha256: str | None = None


class ConditionalAssetUpdater:
    """Download an asset without ever exposing unverified or partial bytes to Rime.

    With ``expected_sha256`` the bytes must match that trusted digest. Without it (upstream
    branch archives), the bytes are published as downloaded and their digest is returned so
    the caller can record it next to the ETag; an ETag is only revalidated while the active
    bytes still hash to the digest recorded with it.
    """

    def __init__(
        self, root: Path, *, transport: httpx.BaseTransport | None = None,
        resolver: ResolverFn | None = None, max_bytes: int = 64 * 1024 * 1024,
        max_redirects: int = 0, timeout: float = 10.0,
    ) -> None:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer.")
        if type(max_redirects) is not int or not 0 <= max_redirects <= 10:
            raise ValueError("max_redirects must be an integer between 0 and 10.")
        self._root = root
        self._transport = transport
        self._resolver = resolver
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._timeout = timeout

    def update(
        self, relative_path: str, url: str, *, expected_sha256: str | None = None, etag: str | None = None,
        etag_sha256: str | None = None,
    ) -> AssetUpdateResult:
        """Revalidate or download, verify, and atomically publish one asset under the pinned root."""
        if expected_sha256 is not None and not _SHA256.fullmatch(expected_sha256):
            raise ValueError("Expected a trusted SHA-256 digest in hexadecimal.")
        pinned = expected_sha256.lower() if expected_sha256 is not None else None
        anchor = pinned if pinned is not None else (
            etag_sha256.lower() if isinstance(etag_sha256, str) and _SHA256.fullmatch(etag_sha256) else None)
        with _pinned_asset(self._root, relative_path) as (parent_fd, name):
            previous_digest = _asset_digest(parent_fd, name)
            # Never revalidate an ETag for missing, corrupt, or differently pinned bytes.
            conditional = _valid_etag(etag) if previous_digest is not None and previous_digest == anchor else None
            headers = {"Accept-Encoding": "identity"}
            if conditional is not None:
                headers["If-None-Match"] = conditional
            staged: _Staged | None = None
            try:
                with _guarded_get(url, headers, transport=self._transport, resolver=self._resolver,
                                  max_redirects=self._max_redirects, timeout=self._timeout) as response:
                    encoding = response.headers.get("content-encoding", "identity")
                    if encoding.strip(" \t").lower() != "identity":
                        return AssetUpdateResult("rejected", conditional, "unsupported_content_encoding")
                    response_etag = response.headers.get("etag")
                    new_etag = _valid_etag(response_etag)
                    if response.status_code == 304 and conditional is not None:
                        if not _asset_matches(parent_fd, name, anchor):
                            return AssetUpdateResult("rejected", None, "active_asset_changed")
                        return AssetUpdateResult(
                            "not_modified", conditional if response_etag is None else new_etag, sha256=anchor)
                    if response.status_code != 200:
                        return AssetUpdateResult("rejected", conditional, f"http_{response.status_code}")
                    staged = _Staged(parent_fd)
                    for chunk in _body_chunks(response, self._transport is not None):
                        if len(chunk) > self._max_bytes - staged.size:
                            return AssetUpdateResult("rejected", conditional, "asset_too_large")
                        staged.write(chunk)
                staged.finish()
                digest = staged.digest()
                if pinned is not None and digest != pinned:
                    return AssetUpdateResult("rejected", conditional, "digest_mismatch")
                if pinned is None and staged.size == 0:
                    return AssetUpdateResult("rejected", conditional, "empty_asset")
                if not _publish(parent_fd, name, staged, previous_digest):
                    return AssetUpdateResult("rejected", None, "active_asset_changed")
                return AssetUpdateResult("updated", new_etag, sha256=digest)
            except _Rejected as rejected:
                return AssetUpdateResult("rejected", conditional, str(rejected.args[0]))
            except (httpx.HTTPError, httpx.InvalidURL):
                return AssetUpdateResult("rejected", conditional, "download_failed")
            finally:
                if staged is not None:
                    staged.discard()


def pinned_sha256(path: Path) -> str | None:
    """SHA-256 of a nonempty regular file reached through real directories only, else None."""
    path = Path(path)
    try:
        with _pinned_asset(path.parent, path.name) as (parent_fd, name):
            digest = _asset_digest(parent_fd, name)
    except (ValueError, FileNotFoundError, NotADirectoryError):
        return None
    return None if digest in (None, _EMPTY_SHA256) else digest


def github_commit_sha(
    repo: str, branch: str, *, transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None, timeout: float = 15.0,
) -> str | None:
    """Return the branch head commit from the GitHub API, or None when it cannot be confirmed."""
    url = f"https://api.github.com/repos/{quote(repo, safe='/')}/commits/{quote(branch, safe='')}"
    headers = {"Accept": "application/vnd.github.sha", "Accept-Encoding": "identity"}
    body = bytearray()
    try:
        with _guarded_get(url, headers, transport=transport, resolver=resolver, max_redirects=0,
                          timeout=timeout) as response:
            if response.status_code != 200:
                return None
            for chunk in _body_chunks(response, transport is not None):
                body.extend(chunk)
                if len(body) > 256:
                    return None
    except (_Rejected, ValueError, httpx.HTTPError, httpx.InvalidURL):
        return None
    text = body.decode("ascii", errors="replace").strip()
    return text if _COMMIT.fullmatch(text) else None


def run_phase(profile: Any, *, dry_run: bool = False, runner: Any = None, **options: Any) -> dict[str, Any]:
    """macctl phase: update upstream assets, compose and verify the overlay, then deploy it."""
    from .rime_phase import run_rime_phase

    return run_rime_phase(profile, dry_run=dry_run, runner=runner, **options)
