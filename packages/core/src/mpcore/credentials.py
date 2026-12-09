"""Scoped credential resolution with strict display redaction and mode checks."""

from __future__ import annotations

import errno
import io
import json
import os
import stat
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict

_REDACTED = "<SecretValue redacted>"
_CACHE_KEY_TYPE = tuple[str, str, str | None, bool, bool, bool]
_STAT_FINGERPRINT_TYPE = tuple[int, int, int, int, int]


class SecretValue:
    """Opaque secret wrapper that prevents accidental leakage through str, repr, or format."""

    __slots__ = ("_raw",)

    def __init__(self, raw: str) -> None:
        if not isinstance(raw, str):
            raise TypeError("SecretValue requires a string.")
        self._raw = raw

    def __repr__(self) -> str:
        return _REDACTED

    def __str__(self) -> str:
        return _REDACTED

    def __format__(self, format_spec: str) -> str:
        return format(_REDACTED, format_spec)

    def reveal(self) -> str:
        """Return the underlying secret string for authorized consumers."""
        return self._raw


class SecretRef(BaseModel):
    """Declarative reference describing where to load a single secret value."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    name: str
    source: Literal["env", "plain_file", "dotenv_key", "json_field"]
    location: str
    key: str | None = None
    strip: bool = True
    require_mode_0600: bool = False
    tighten_mode_0600: bool = False
    cache_by_mtime: bool = False


def _stat_fingerprint(st: os.stat_result) -> _STAT_FINGERPRINT_TYPE:
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


def _validate_secret_stat(
    st: os.stat_result,
    *,
    require_mode_0600: bool,
    ref_name: str,
    fd: int | None = None,
    tighten_mode_0600: bool = False,
) -> os.stat_result:
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Credential source for {ref_name!r} must be a regular file.")
    perms = stat.S_IMODE(st.st_mode)
    if require_mode_0600 and perms != 0o600:
        if tighten_mode_0600 and not (perms & stat.S_IWOTH):
            if fd is not None:
                try:
                    os.fchmod(fd, 0o600)
                    st = os.fstat(fd)
                    sys.stderr.write(
                        f"[credentials] tightened legacy mode {oct(perms)} to 0o600 for {ref_name!r}\n"
                    )
                    return st
                except OSError as exc:
                    sys.stderr.write(
                        f"[credentials] warning: legacy mode {oct(perms)} for {ref_name!r} "
                        f"could not be tightened to 0o600 ({exc.strerror or exc})\n"
                    )
                    return st
            sys.stderr.write(f"[credentials] warning: accepting legacy mode {oct(perms)} for {ref_name!r}\n")
            return st
        raise PermissionError(
            f"Credential file for {ref_name!r} has insecure mode {oct(perms)}; expected 0o600."
        )
    return st


def _open_secret_fd(
    path: Path,
    *,
    require_mode_0600: bool,
    ref_name: str,
    tighten_mode_0600: bool = False,
) -> tuple[int, os.stat_result] | None:
    open_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, open_flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Credential source for {ref_name!r} refuses symlink targets.") from None
        raise OSError(f"Failed to open credential file for {ref_name!r}: {exc.strerror or exc}") from None

    try:
        st = os.fstat(fd)
        st = _validate_secret_stat(
            st,
            require_mode_0600=require_mode_0600,
            ref_name=ref_name,
            fd=fd,
            tighten_mode_0600=tighten_mode_0600,
        )
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _read_secret_from_fd(fd: int) -> bytes:
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def _extract_json_field(data: bytes, key: str, ref_name: str) -> str | None:
    try:
        payload: Any = json.loads(data.decode("utf-8"))
    except Exception:
        raise ValueError(f"Malformed JSON credential file for {ref_name!r}.") from None

    current: Any = payload
    for segment in key.split("."):
        if not isinstance(current, Mapping) or segment not in current:
            return None
        current = current[segment]
    if current is None:
        return None
    if not isinstance(current, str):
        raise ValueError(f"JSON credential field for {ref_name!r} must be a string.")
    return current


def _extract_from_bytes(ref: SecretRef, data: bytes) -> str | None:
    if ref.source == "plain_file":
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"Credential file for {ref.name!r} is not valid UTF-8.") from None

    if not ref.key:
        raise ValueError(f"SecretRef {ref.name!r} with source={ref.source!r} requires a non-empty key.")

    if ref.source == "dotenv_key":
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"Dotenv credential file for {ref.name!r} is not valid UTF-8.") from None
        parsed = dotenv_values(stream=io.StringIO(text), interpolate=False)
        return parsed.get(ref.key)

    if ref.source == "json_field":
        return _extract_json_field(data, ref.key, ref.name)

    raise ValueError(f"Unsupported file credential source: {ref.source!r}")


def _finalize_secret(raw: str | None, *, strip: bool) -> SecretValue | None:
    if raw is None:
        return None
    value = raw.strip() if strip else raw
    if not value:
        return None
    return SecretValue(value)


class CredentialBroker:
    """Resolves typed SecretRef entries with mode enforcement and optional mtime caching."""

    def __init__(self, *, env: Mapping[str, str] | None = None) -> None:
        self._env = env
        self._lock = threading.Lock()
        self._cache: dict[_CACHE_KEY_TYPE, tuple[_STAT_FINGERPRINT_TYPE, SecretValue | None]] = {}

    def resolve(self, ref: SecretRef) -> SecretValue | None:
        """Resolve a SecretRef into a redacted SecretValue, or None when absent or empty."""
        if ref.source == "env":
            env_map = os.environ if self._env is None else self._env
            return _finalize_secret(env_map.get(ref.location), strip=ref.strip)

        path = Path(ref.location).expanduser()
        cache_key: _CACHE_KEY_TYPE = (
            str(path),
            ref.source,
            ref.key,
            ref.strip,
            ref.require_mode_0600,
            ref.tighten_mode_0600,
        )

        try:
            opened = _open_secret_fd(
                path,
                require_mode_0600=ref.require_mode_0600,
                ref_name=ref.name,
                tighten_mode_0600=ref.tighten_mode_0600,
            )
        except BaseException:
            if ref.cache_by_mtime:
                with self._lock:
                    self._cache.pop(cache_key, None)
            raise

        if opened is None:
            if ref.cache_by_mtime:
                with self._lock:
                    self._cache.pop(cache_key, None)
            return None

        fd, st = opened
        fingerprint = _stat_fingerprint(st)
        if ref.cache_by_mtime:
            with self._lock:
                cached = self._cache.get(cache_key)
                if cached is not None and cached[0] == fingerprint:
                    os.close(fd)
                    return cached[1]

        data = _read_secret_from_fd(fd)
        raw_value = _extract_from_bytes(ref, data)
        secret = _finalize_secret(raw_value, strip=ref.strip)
        if ref.cache_by_mtime:
            with self._lock:
                self._cache[cache_key] = (fingerprint, secret)
        return secret


def resolve_secret(
    ref: SecretRef,
    *,
    env: Mapping[str, str] | None = None,
) -> SecretValue | None:
    """Resolve one SecretRef using a single-use CredentialBroker."""
    return CredentialBroker(env=env).resolve(ref)
