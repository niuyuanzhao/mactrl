"""LaunchAgent helper that answers Rime Lua rerank and generative requests over file IPC."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import select
import stat
import sys
import time
from typing import Any

from mpcore.launchd import ServiceSpec

from .rime_backends import (
    DEFAULT_GATEWAY_URL,
    AXSettings,
    RerankBackend,
    backend_by_name,
    clean_context,
    resolve_context,
)
from .rime_protocol import MAX_REQUEST_BYTES, build_response, encode_response, parse_request

MAX_RERANK_REQUEST_BYTES = MAX_REQUEST_BYTES
# The Lua clients write /tmp/rime_context_rerank.*; /tmp is a symlink to /private/tmp and the
# pinned parent open refuses symlinks, so the helper names the resolved directory.
DEFAULT_REQUEST_PATH = "/private/tmp/rime_context_rerank.in"
DEFAULT_RESPONSE_PATH = "/private/tmp/rime_context_rerank.out"
DEFAULT_BACKEND = "gen:im-model"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
_EVENT_FLAGS = getattr(os, "O_EVTONLY", os.O_RDONLY) | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
_LOCK_FLAGS = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
_TMP_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_FileSignature = tuple[int, int, int, int, int]
_DEFAULT_LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def _normalize_system_tmp_parent(parent: Path) -> Path:
    """Resolve macOS's well-known ``/tmp`` -> ``/private/tmp`` alias without bypassing user symlink checks."""
    text = os.fspath(parent)
    if text == "/tmp":
        return Path(os.path.realpath("/tmp"))
    if text.startswith("/tmp/"):
        return Path(os.path.realpath("/tmp")) / text[len("/tmp/"):]
    return parent


def _validate_file_path(raw_path: Path | str, field: str) -> tuple[Path, str]:
    raw_text = os.fspath(raw_path)
    if not isinstance(raw_text, str):
        raise ValueError(f"{field} must be a filesystem path string.")
    if not raw_text or "\x00" in raw_text:
        raise ValueError(f"{field} must be nonempty without NUL bytes.")
    if raw_text in (".", "..", "/"):
        raise ValueError(f"{field} must refer to a regular file path, not {raw_text!r}.")
    if raw_text.endswith("/"):
        raise ValueError(f"{field} must refer to a file, not a directory path.")
    path = Path(raw_text)
    leaf = path.name
    if not leaf or leaf in (".", ".."):
        raise ValueError(f"{field} must have a concrete file name.")
    parent_text = os.fspath(path.parent)
    if not parent_text:
        parent_text = "."
    return Path(parent_text), leaf


def _open_parent_dir_fd(parent: Path, field: str) -> int:
    resolved_parent = _normalize_system_tmp_parent(parent)
    try:
        return os.open(os.fspath(resolved_parent), _DIR_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            try:
                if stat.S_ISLNK(os.lstat(resolved_parent).st_mode):
                    raise ValueError(f"{field} parent directory must not be a symlink.") from exc
            except OSError:
                pass
            if exc.errno == errno.ELOOP:
                raise ValueError(f"{field} parent directory must not be a symlink.") from exc
            raise ValueError(f"{field} parent path must be a real directory.") from exc
        raise


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError("Short write while publishing rerank response.")
        written += step


def _fsync_dir_fd(dir_fd: int) -> None:
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM):
            raise


def _read_bounded_regular_file(path: Path | str, *, max_bytes: int = MAX_RERANK_REQUEST_BYTES) -> bytes:
    """Open path anchored at a non-symlink parent dir_fd without following symlinks or blocking on FIFOs."""
    parent, leaf = _validate_file_path(path, "Rerank input path")
    parent_fd = _open_parent_dir_fd(parent, "Rerank input path")
    try:
        try:
            fd = os.open(leaf, _READ_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("Rerank input path must not be a symlink.") from exc
            if exc.errno == errno.EISDIR:
                raise ValueError("Rerank input path must be a regular file.") from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("Rerank input path must be a regular file.")
            if st.st_size > max_bytes:
                raise ValueError(f"Rerank input exceeds {max_bytes} bytes.")
            chunks = bytearray()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                if len(chunks) + len(chunk) > max_bytes:
                    raise ValueError(f"Rerank input exceeds {max_bytes} bytes.")
                chunks.extend(chunk)
            return bytes(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _write_atomic_pinned(output_path: Path | str, data: bytes) -> None:
    """Atomically publish data through a pinned non-symlink parent dir_fd under an exclusive flock."""
    parent, leaf = _validate_file_path(output_path, "Rerank output path")
    parent_fd = _open_parent_dir_fd(parent, "Rerank output path")
    try:
        lock_name = f".{leaf}.lock"
        try:
            lock_fd = os.open(lock_name, _LOCK_FLAGS, 0o600, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("Rerank output lock path must not be a symlink.") from exc
            raise
        try:
            lock_st = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_st.st_mode):
                raise ValueError("Rerank output lock path must be a regular file.")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                try:
                    existing = os.lstat(leaf, dir_fd=parent_fd)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if stat.S_ISLNK(existing.st_mode):
                        raise ValueError("Rerank output path must not be a symlink.")
                    if not stat.S_ISREG(existing.st_mode):
                        raise ValueError("Rerank output path must be a regular file.")

                tmp_name: str | None = None
                tmp_fd: int | None = None
                for _ in range(32):
                    candidate = f".{leaf}.{secrets.token_hex(8)}.tmp"
                    try:
                        tmp_fd = os.open(candidate, _TMP_WRITE_FLAGS, 0o600, dir_fd=parent_fd)
                        tmp_name = candidate
                        break
                    except FileExistsError:
                        continue
                if tmp_fd is None or tmp_name is None:
                    raise OSError("Unable to allocate unique temporary output file.")

                replaced = False
                try:
                    try:
                        _write_all_fd(tmp_fd, data)
                        os.fchmod(tmp_fd, 0o600)
                        os.fsync(tmp_fd)
                    finally:
                        os.close(tmp_fd)
                    os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    replaced = True
                    _fsync_dir_fd(parent_fd)
                finally:
                    if not replaced:
                        try:
                            os.unlink(tmp_name, dir_fd=parent_fd)
                        except OSError:
                            pass
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    finally:
        os.close(parent_fd)


def score_request(
    backend: RerankBackend, request_text: str | bytes, *, ax: AXSettings = AXSettings(), verbose: bool = False,
) -> dict[str, Any]:
    """Score one request: resolve and clean the scoring context, run the backend, build the response."""
    request = parse_request(request_text)
    if backend.name.startswith("gen:"):
        # The Lua processor already sends the context it read from Rime; skip the AX round trip.
        before, after, ax_info = request.context_before, request.context_after, {"source": "request"}
    else:
        before, after, ax_info = resolve_context(
            request.context_before, request.context_after, request.preedit_variants, ax)
    scoring_before, scoring_after = clean_context(before), clean_context(after)
    if (scoring_before, scoring_after) != (before, after):
        ax_info = {**ax_info, "post_cleaned": True}
    scores = backend.score(request.with_context(scoring_before, scoring_after))
    response = build_response(
        request, scoring_before=scoring_before, scoring_after=scoring_after,
        scores=scores, ax_info=ax_info, generated=backend.last_generated or "",
    )
    if verbose:
        ranked = sorted(zip(response["candidates"], response["scores"]), key=lambda pair: -pair[1])
        top = ", ".join(f"{candidate}={score:.2f}" for candidate, score in ranked[:5])
        print(
            f"[rerank] input={request.input!r} ax={ax_info.get('source', '?')} app={ax_info.get('app_name', '')!r}"
            f" before=...{scoring_before.replace(chr(10), ' ')[-32:]!r}"
            f" after={scoring_after.replace(chr(10), ' ')[:32]!r}... top=[{top}]",
            file=sys.stderr, flush=True,
        )
    return response


def process_rerank_file(
    input_path: Path | str, output_path: Path | str, *, backend: RerankBackend,
    ax: AXSettings = AXSettings(), verbose: bool = False,
) -> dict[str, Any]:
    """Read one bounded request file, score it, and publish the response atomically."""
    raw_bytes = _read_bounded_regular_file(input_path, max_bytes=MAX_RERANK_REQUEST_BYTES)
    response = score_request(backend, raw_bytes, ax=ax, verbose=verbose)
    _write_atomic_pinned(output_path, encode_response(response))
    return response


def _input_signature(path: Path | str) -> _FileSignature | None:
    parent, leaf = _validate_file_path(path, "Rerank input path")
    resolved_parent = _normalize_system_tmp_parent(parent)
    try:
        parent_fd = os.open(os.fspath(resolved_parent), _DIR_FLAGS)
    except FileNotFoundError:
        return None
    try:
        try:
            st = os.lstat(leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    finally:
        os.close(parent_fd)


def _redact_watch_error(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return f"ValueError: {exc}"
    if isinstance(exc, OSError):
        err_code = errno.errorcode.get(exc.errno, "OSError") if exc.errno is not None else "OSError"
        return f"{type(exc).__name__}({err_code})"
    return type(exc).__name__


def _read_request_version(raw_in: str, sig: _FileSignature) -> bytes | None:
    """Read the request bytes of version ``sig``; None when the file was replaced or rewritten meanwhile.

    The signature is checked again after the read, so returned bytes belong to ``sig``. ValueError
    (symlink or FIFO swapped in, oversize) is final for this version; OSError (for example the file
    vanished between the metadata check and the open) is transient.
    """
    raw = _read_bounded_regular_file(raw_in, max_bytes=MAX_RERANK_REQUEST_BYTES)
    return raw if _input_signature(raw_in) == sig else None


def watch_rerank_loop(
    input_path: Path | str,
    output_path: Path | str,
    *,
    backend: RerankBackend,
    ax: AXSettings = AXSettings(),
    verbose: bool = False,
    poll_interval_s: float = 0.05,
    max_iterations: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Answer each new request file version at most once; ``sleep_fn`` waits between metadata checks.

    A version is claimed once its bytes have been read, so it is never scored again, even when
    scoring or publishing the response fails. Read failures and reads torn by a concurrent rewrite
    leave the version unclaimed, and the next tick reads it again.
    """
    if isinstance(poll_interval_s, bool) or not isinstance(poll_interval_s, (int, float)):
        raise ValueError("poll_interval_s must be a positive finite number.")
    interval = float(poll_interval_s)
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("poll_interval_s must be a positive finite number.")
    if max_iterations is not None and (type(max_iterations) is not int or max_iterations < 0):
        raise ValueError("max_iterations must be a non-negative integer or None.")

    _validate_file_path(input_path, "Rerank input path")
    _validate_file_path(output_path, "Rerank output path")
    raw_in = os.fspath(input_path)
    raw_out = os.fspath(output_path)

    last_sig: _FileSignature | None = None
    processed = 0
    errors = 0
    iterations = 0
    last_response: dict[str, Any] | None = None
    last_error: str | None = None

    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            sig = _input_signature(raw_in)
        except OSError as exc:
            errors += 1
            last_error = _redact_watch_error(exc)
        else:
            if sig is None:
                last_sig = None
            elif sig != last_sig:
                try:
                    raw = _read_request_version(raw_in, sig)
                except OSError as exc:
                    # Transient read failure: leave the version unclaimed so the next tick retries it.
                    errors += 1
                    last_error = _redact_watch_error(exc)
                except Exception as exc:
                    last_sig = sig  # Final for this version (symlink or FIFO swapped in, oversize).
                    errors += 1
                    last_error = _redact_watch_error(exc)
                else:
                    if raw is not None:
                        # Claim before scoring: a failed score or response write must not
                        # send the same request to the backend on every later tick.
                        last_sig = sig
                        try:
                            response = score_request(backend, raw, ax=ax, verbose=verbose)
                            _write_atomic_pinned(raw_out, encode_response(response))
                        except Exception as exc:
                            errors += 1
                            last_error = _redact_watch_error(exc)
                        else:
                            last_response = response
                            processed += 1
        if max_iterations is not None and iterations >= max_iterations:
            break
        sleep_fn(interval)

    return {
        "iterations": iterations,
        "processed": processed,
        "errors": errors,
        "last_response": last_response,
        "last_error": last_error,
    }


class KqueueWaker:
    """Wake a waiter when the request directory or the current request file changes.

    Watches the pinned parent directory (atomic renames) and the current request inode
    (in-place rewrites), re-arming the file watch when the inode changes. ``wait`` returns
    on the first event or after ``timeout`` seconds, so polling remains the fallback.
    """

    _NOTES = ("KQ_NOTE_WRITE", "KQ_NOTE_EXTEND", "KQ_NOTE_ATTRIB", "KQ_NOTE_DELETE", "KQ_NOTE_RENAME")

    def __init__(self, input_path: Path | str) -> None:
        parent, self._leaf = _validate_file_path(input_path, "Rerank input path")
        self._kqueue = select.kqueue()
        self._file_fd: int | None = None
        self._file_identity: tuple[int, int] | None = None
        try:
            self._dir_fd = _open_parent_dir_fd(parent, "Rerank input path")
        except BaseException:
            self._kqueue.close()
            raise
        self._fflags = 0
        for name in self._NOTES:
            self._fflags |= getattr(select, name)
        self._watch(self._dir_fd)
        self._rearm_file()

    def _watch(self, fd: int) -> None:
        event = select.kevent(
            fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=self._fflags)
        self._kqueue.control([event], 0, 0)

    def _close_file(self) -> None:
        if self._file_fd is not None:
            os.close(self._file_fd)  # Closing the descriptor removes its kevent.
        self._file_fd = None
        self._file_identity = None

    def _rearm_file(self) -> None:
        try:
            info = os.lstat(self._leaf, dir_fd=self._dir_fd)
        except FileNotFoundError:
            info = None
        identity = (info.st_dev, info.st_ino) if info is not None and stat.S_ISREG(info.st_mode) else None
        if identity == self._file_identity:
            return
        self._close_file()
        if identity is None:
            return
        try:
            fd = os.open(self._leaf, _EVENT_FLAGS, dir_fd=self._dir_fd)
        except OSError:
            return
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != identity or not stat.S_ISREG(opened.st_mode):
            os.close(fd)
            return
        self._file_fd, self._file_identity = fd, identity
        self._watch(fd)

    def wait(self, timeout: float) -> None:
        """Block until a watched vnode changes or ``timeout`` seconds pass."""
        self._rearm_file()
        self._kqueue.control(None, 16, max(0.0, float(timeout)))

    def close(self) -> None:
        """Release the kqueue and every watched descriptor."""
        self._close_file()
        if self._dir_fd >= 0:
            os.close(self._dir_fd)
            self._dir_fd = -1
        self._kqueue.close()

    def __enter__(self) -> KqueueWaker:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _absolute(value: str, field: str) -> str:
    if not value or "\x00" in value or not os.path.isabs(value):
        raise ValueError(f"{field} must be an absolute path.")
    return value


def rerank_service_spec(
    *, label: str, anchor: str | None, python: str, input_path: str, output_path: str, backend: str,
    gateway_url: str, log_path: str, ax_binary: str | None = None, verbose: bool = True,
    throttle_interval: int | None = None, environment: Mapping[str, str] | None = None,
) -> ServiceSpec:
    """LaunchAgent declaration; with a TCC anchor, the anchor is ``ProgramArguments[0]`` and execs the helper."""
    arguments = [
        _absolute(python, "python"), "-m", "rime_rerank.rime_daemon", "--watch",
        "--input", _absolute(input_path, "input_path"), "--output", _absolute(output_path, "output_path"),
        "--backend", backend, "--gateway-url", gateway_url,
    ]
    if anchor is not None:
        arguments = [_absolute(anchor, "anchor"), "--", *arguments]
    if ax_binary is not None:
        arguments += ["--ax-binary", _absolute(ax_binary, "ax_binary")]
    if verbose:
        arguments.append("--verbose")
    home_dir = str(Path.home())
    local_bin = str(Path.home() / ".local" / "bin")
    default_env = {
        "HOME": home_dir,
        "LANG": "en_US.UTF-8",
        "PATH": f"{local_bin}:{_DEFAULT_LAUNCHD_PATH}",
    }
    merged_env = {**default_env, **dict(environment or {})}
    return ServiceSpec(
        label=label, program_arguments=arguments, run_at_load=True, keep_alive=True, process_type="Interactive",
        throttle_interval=throttle_interval, environment_variables=merged_env,
        stdout_path=_absolute(log_path, "log_path"), stderr_path=log_path,
    )


def _positive_number(text: str) -> float:
    """Parse a positive finite number for a flag or an environment value."""
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive finite number, got {text!r}")
    return value


def _positive_integer(text: str) -> int:
    """Parse a positive base-10 integer (ASCII digits only) for a flag or an environment value."""
    if not (text.isascii() and text.isdigit()) or int(text) <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {text!r}")
    return int(text)


def _seconds_as_ms(text: str) -> float:
    """Legacy ``--ax-timeout`` took seconds; store it as the milliseconds ``--ax-timeout-ms`` takes."""
    return _positive_number(text) * 1000.0


_SWITCH_WORDS = {
    "1": True, "true": True, "yes": True, "on": True, "0": False, "false": False, "no": False, "off": False,
}


def _switch(text: str) -> bool:
    """Parse an on/off environment value (legacy writes ``0`` or ``1``)."""
    try:
        return _SWITCH_WORDS[text.strip().lower()]
    except KeyError:
        raise argparse.ArgumentTypeError(f"must be 0/1, true/false, yes/no or on/off, got {text!r}") from None


# argparse dest -> (legacy environment variable, parser, built-in default). The flag wins, then a
# nonempty variable, then the default; empty counts as unset, like run-helper.sh's ${VAR:-default}.
_ENV_DEFAULTS: dict[str, tuple[str, Callable[[str], Any], Any]] = {
    "input": ("RIME_CONTEXT_RERANK_IN", str, DEFAULT_REQUEST_PATH),
    "output": ("RIME_CONTEXT_RERANK_OUT", str, DEFAULT_RESPONSE_PATH),
    "backend": ("RIME_CONTEXT_RERANK_BACKEND", str, DEFAULT_BACKEND),
    "ax_binary": ("RIME_CONTEXT_RERANK_AX_BIN", str, ""),
    "ax_timeout_ms": ("RIME_CONTEXT_RERANK_AX_TIMEOUT_MS", _positive_number, 200.0),
    "ax_max_chars": ("RIME_CONTEXT_RERANK_AX_MAX_CHARS", _positive_integer, 96),
    "verbose": ("RIME_CONTEXT_RERANK_VERBOSE", _switch, False),
}


def _env_help(dest: str, text: str) -> str:
    name, _, default = _ENV_DEFAULTS[dest]
    return f"{text} Default: ${name}, else {default!r}."


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rime-rerank-daemon", description="Rime rerank and generative helper over file IPC.")
    # Environment-backed options default to None; _apply_env_defaults fills them after parsing.
    parser.add_argument("--input", "--request", dest="input", default=None,
                        help=_env_help("input", "Request file written by the Lua clients."))
    parser.add_argument("--output", "--response", dest="output", default=None,
                        help=_env_help("output", "Response file read by the Lua clients."))
    parser.add_argument("--backend", default=None, help=_env_help("backend", "'deterministic' or 'gen:<route>'."))
    parser.add_argument("--gateway-url", default=DEFAULT_GATEWAY_URL, help="Loopback model gateway base URL.")
    parser.add_argument("--ax-binary", default=None,
                        help=_env_help("ax_binary", "Accessibility context probe; empty disables it."))
    timeout = parser.add_mutually_exclusive_group()
    timeout.add_argument("--ax-timeout-ms", dest="ax_timeout_ms", type=_positive_number, default=None,
                         help=_env_help("ax_timeout_ms", "AX probe timeout in milliseconds."))
    timeout.add_argument("--ax-timeout", dest="ax_timeout_ms", type=_seconds_as_ms, default=None, metavar="SECONDS",
                         help="Legacy spelling: AX probe timeout in seconds.")
    parser.add_argument("--ax-max-chars", type=_positive_integer, default=None,
                        help=_env_help("ax_max_chars", "Per-side AX context cap in characters."))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="Process the request file once and exit (the default).")
    mode.add_argument("--watch", action="store_true", help="Keep answering new request versions.")
    parser.add_argument("--poll-interval", "--interval", dest="poll_interval", type=float, default=1.0,
                        help="Fallback metadata poll interval in seconds; kqueue events wake earlier.")
    parser.add_argument("--max-iterations", type=int, default=None, help="Iteration cap for bounded --watch runs.")
    parser.add_argument("--verbose", action=argparse.BooleanOptionalAction, default=None,
                        help=_env_help("verbose", "Log one ranking summary line per request to stderr."))
    parser.add_argument("--json", dest="emit_json", action="store_true", help="Emit a JSON result on stdout.")
    return parser


def _apply_env_defaults(
    args: argparse.Namespace, environ: Mapping[str, str], parser: argparse.ArgumentParser,
) -> None:
    """Fill options not given on the command line from RIME_CONTEXT_RERANK_*, else the built-in default.

    Only consulted variables are parsed, so a bad value under an explicit flag is ignored; a bad
    consulted value is a usage error (exit 2) naming the variable.
    """
    for dest, (name, parse, default) in _ENV_DEFAULTS.items():
        if getattr(args, dest) is not None:
            continue
        raw = environ.get(name, "")
        if raw == "":
            setattr(args, dest, default)
            continue
        try:
            setattr(args, dest, parse(raw))
        except argparse.ArgumentTypeError as exc:
            parser.error(f"{name} {exc}")


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """CLI entrypoint for ``python -m rime_rerank.rime_daemon``; ``environ`` defaults to ``os.environ``."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    _apply_env_defaults(args, os.environ if environ is None else environ, parser)
    waker: KqueueWaker | None = None
    try:
        backend = backend_by_name(args.backend, gateway_url=args.gateway_url)
        ax = AXSettings(binary=args.ax_binary or None, timeout_s=args.ax_timeout_ms / 1000.0,
                        max_chars=args.ax_max_chars)
        if args.watch:
            sleep_fn: Callable[[float], None] = time.sleep
            if hasattr(select, "kqueue"):
                waker = KqueueWaker(args.input)
                sleep_fn = waker.wait
            try:
                result = watch_rerank_loop(
                    args.input, args.output, backend=backend, ax=ax, verbose=args.verbose,
                    poll_interval_s=args.poll_interval, max_iterations=args.max_iterations, sleep_fn=sleep_fn,
                )
            except KeyboardInterrupt:
                if args.emit_json:
                    print(json.dumps({"status": "interrupted", "errors": 0}, sort_keys=True))
                return 0
            exit_code = 0 if result["errors"] == 0 else 1
        else:
            result = process_rerank_file(args.input, args.output, backend=backend, ax=ax, verbose=args.verbose)
            if result["generated"] and not args.emit_json:
                print(result["generated"], flush=True)
            exit_code = 0
    except Exception as exc:
        safe_message = str(exc) if isinstance(exc, ValueError) else _redact_watch_error(exc)
        if args.emit_json:
            print(json.dumps({"status": "error", "error": type(exc).__name__, "message": safe_message}, sort_keys=True))
        else:
            print(f"error: {type(exc).__name__}: {safe_message}", file=sys.stderr)
        return 1
    finally:
        if waker is not None:
            waker.close()

    if args.emit_json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
