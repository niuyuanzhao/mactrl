"""LaunchAgent foreground server and ensure wrapper for isolated tmux sockets."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import time
from typing import Any

from mpcore.paths import stable_python
from mpcore.process import ProcessResult, run_argv
from mpcore.tmux import TmuxTarget, probe_server_pid

from .paths import assets_dir

DEFAULT_TMUX_BIN = "/opt/homebrew/bin/tmux"
DEFAULT_LAUNCHCTL_BIN = "/bin/launchctl"
DEFAULT_ANCHOR_LABEL = "org.macos-platform.tmux"
DEFAULT_ANCHOR_WAIT_POLLS = 40
DEFAULT_ANCHOR_WAIT_INTERVAL_S = 0.25
RunnerFn = Callable[[Sequence[str]], ProcessResult]
ExecFn = Callable[[str, Sequence[str]], Any]

_SOCKET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ANCHOR_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_LAUNCHCTL_PID_RE = re.compile(r"^\s*pid\s*=\s*(\d+)\s*$", re.MULTILINE)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _validate_socket_name(socket_name: str) -> str:
    if not isinstance(socket_name, str) or not socket_name or "\x00" in socket_name:
        raise ValueError("socket_name must be a nonempty string without NUL bytes.")
    if socket_name == "default":
        raise ValueError("socket_name must not be 'default'; use an isolated socket name.")
    if ".." in socket_name or "/" in socket_name or "\\" in socket_name:
        raise ValueError("socket_name must not contain path separators or '..'.")
    if _has_control_chars(socket_name) or any(ch.isspace() for ch in socket_name):
        raise ValueError("socket_name must not contain whitespace or control characters.")
    if not _SOCKET_NAME_RE.fullmatch(socket_name):
        raise ValueError("socket_name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$.")
    return socket_name


def _validate_session_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip() or "\x00" in name:
        raise ValueError("create_session must be a nonempty string without NUL bytes.")
    if name.startswith("-"):
        raise ValueError("create_session must not start with '-'.")
    if _has_control_chars(name):
        raise ValueError("create_session must not contain control characters.")
    if ":" in name or ";" in name:
        raise ValueError("create_session must not contain ':' or ';'.")
    return name


def _validate_tmux_bin(tmux_bin: str) -> str:
    if not isinstance(tmux_bin, str) or not tmux_bin or "\x00" in tmux_bin:
        raise ValueError("tmux_bin must be a nonempty string without NUL bytes.")
    if tmux_bin != tmux_bin.strip():
        raise ValueError("tmux_bin must not have leading or trailing whitespace.")
    if tmux_bin.startswith("-"):
        raise ValueError("tmux_bin must not start with '-'.")
    if _has_control_chars(tmux_bin):
        raise ValueError("tmux_bin must not contain control characters.")
    return tmux_bin


def _validate_anchor_label(label: str | None) -> str | None:
    if label is None:
        return None
    if not isinstance(label, str) or not label.strip() or "\x00" in label:
        raise ValueError("anchor_label must be a nonempty launchd label without NUL bytes.")
    cleaned = label.strip()
    if ".." in cleaned or not _ANCHOR_LABEL_RE.fullmatch(cleaned):
        raise ValueError(f"invalid anchor_label: {label!r}")
    return cleaned


def _validate_config_path(
    config_path: Path | str | None,
    *,
    require_exists: bool = False,
) -> Path | None:
    if config_path is None:
        return None
    raw_text = os.fspath(config_path)
    if not isinstance(raw_text, str) or not raw_text or "\x00" in raw_text:
        raise ValueError("config_path must be a nonempty path without NUL bytes.")
    if raw_text == "-" or raw_text.startswith("-"):
        raise ValueError("config_path must not start with '-'.")
    if raw_text in (".", "..", "/") or raw_text.endswith("/"):
        raise ValueError("config_path must refer to a regular configuration file.")
    path = Path(raw_text).absolute()
    if require_exists:
        try:
            st = os.lstat(path)
        except FileNotFoundError as exc:
            raise ValueError("config_path does not exist.") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError("config_path must not be a symlink.")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("config_path must be a regular file.")
    return path


def main_config_path() -> Path:
    """Return the version-agnostic path to the main tmux configuration of the dedicated server."""
    return assets_dir() / "tmux.conf"


def native_selection_config_path() -> Path:
    """Return the version-agnostic path to the portable tmux native-selection configuration."""
    return assets_dir() / "tmux-native-selection.conf"


def launcher_script_path() -> Path:
    """Return the ``claude-select`` binary: override, sibling asset, PATH, then ~/.local/bin or Homebrew."""
    override = (os.environ.get("CLAUDE_SELECT_BIN") or "").strip()
    if override:
        return Path(override)
    sibling = assets_dir() / "claude-select"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    found = shutil.which("claude-select")
    if found:
        return Path(found)
    brew_prefix = (os.environ.get("HOMEBREW_PREFIX") or "").strip() or "/opt/homebrew"
    for candidate in (
        Path.home() / ".local" / "bin" / "claude-select",
        Path(brew_prefix) / "bin" / "claude-select",
        Path("/opt/homebrew/bin/claude-select"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return Path(brew_prefix) / "bin" / "claude-select"


def _recordable_python() -> str | None:
    """The running interpreter spelled version-agnostically, or None when unusable in a tmux argument."""
    python = stable_python()
    return python if python and not _has_control_chars(python) else None


def _default_mp_python() -> str | None:
    configured = (os.environ.get("MP_PYTHON") or "").strip()
    if configured and not _has_control_chars(configured):
        return configured
    return _recordable_python()


def build_tmux_foreground_argv(
    socket_name: str,
    *,
    config_path: Path | str | None = None,
    tmux_bin: str = DEFAULT_TMUX_BIN,
) -> list[str]:
    """Build argv for launching tmux in foreground daemon mode (-D) on an isolated socket."""
    socket = _validate_socket_name(socket_name)
    binary = _validate_tmux_bin(tmux_bin)
    conf = _validate_config_path(config_path, require_exists=False)
    argv = [binary, "-L", socket]
    if conf is not None:
        argv.extend(["-f", str(conf)])
    argv.append("-D")
    return argv


def _parse_session_names(stdout: bytes) -> list[str]:
    text = stdout.decode("utf-8", errors="replace")
    sessions: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line:
            sessions.append(line)
    return sessions


def _probe_server_alive(
    socket_name: str,
    *,
    tmux_bin: str,
    runner: RunnerFn,
) -> tuple[bool | None, int | None, bool, ProcessResult]:
    """Probe whether a tmux server answers on ``socket_name`` (succeeds even with 0 sessions)."""
    probe = probe_server_pid(TmuxTarget(socket=socket_name), runner=runner, tmux_bin=tmux_bin)
    if probe.status == "timeout":
        return None, None, True, probe.result
    return (probe.status == "alive"), probe.pid, False, probe.result


def _list_live_sessions(
    socket_name: str,
    *,
    tmux_bin: str,
    runner: RunnerFn,
) -> list[str]:
    list_argv = [tmux_bin, "-L", socket_name, "list-sessions", "-F", "#{session_name}"]
    result = runner(list_argv)
    if result.timed_out or result.returncode != 0:
        return []
    return _parse_session_names(result.stdout)


def _effective_anchor_label(socket_name: str, anchor_label: str | None) -> str | None:
    if anchor_label is not None:
        return _validate_anchor_label(anchor_label)
    # Match legacy host/ensure-tmux.sh:24-26: only the canonical "claude" socket defaults
    # to the dedicated anchor job; private test sockets never signal it unless named explicitly.
    # With TMUX_TMPDIR the same name means a socket in another folder, not the one that job serves.
    return DEFAULT_ANCHOR_LABEL if socket_name == "claude" and not os.environ.get("TMUX_TMPDIR") else None


def _kick_and_wait_anchor(
    socket_name: str,
    *,
    anchor_label: str,
    tmux_bin: str,
    launchctl_bin: str,
    uid: int,
    runner: RunnerFn,
    sleep_fn: Callable[[float], None],
    wait_polls: int,
    wait_interval_s: float,
) -> tuple[bool, bool, ProcessResult]:
    """Check if ``anchor_label`` is loaded in launchd; if so, SIGHUP or kickstart it and wait.

    Returns ``(anchor_loaded, server_up, last_result)``. Never spawns a competing tmux server.
    """
    target = f"gui/{uid}/{anchor_label}"
    print_res = runner([launchctl_bin, "print", target])
    if print_res.timed_out:
        raise RuntimeError(f"Timed out probing launchd anchor job {anchor_label}.")
    if print_res.returncode != 0:
        return False, False, print_res

    printed = print_res.stdout.decode("utf-8", errors="replace")
    if _LAUNCHCTL_PID_RE.search(printed):
        runner([launchctl_bin, "kill", "SIGHUP", target])
    else:
        runner([launchctl_bin, "kickstart", target])

    last_probe = print_res
    for _ in range(max(0, wait_polls)):
        alive, _, timed_out, probe_res = _probe_server_alive(
            socket_name,
            tmux_bin=tmux_bin,
            runner=runner,
        )
        last_probe = probe_res
        if alive is True:
            return True, True, probe_res
        if timed_out:
            raise RuntimeError("Timed out probing tmux server while waiting for anchor job.")
        sleep_fn(wait_interval_s)

    # Re-check once after the final sleep interval.
    alive, _, timed_out, probe_res = _probe_server_alive(
        socket_name,
        tmux_bin=tmux_bin,
        runner=runner,
    )
    if timed_out:
        raise RuntimeError("Timed out probing tmux server while waiting for anchor job.")
    if alive is True:
        return True, True, probe_res
    return True, False, probe_res if last_probe is print_res else last_probe


def _resolve_launcher_command(launcher_command: Sequence[str] | str | None) -> str | None:
    if launcher_command is None:
        script = launcher_script_path()
        if script.is_file():
            return f"{shlex.quote(str(script))} --launcher"
        return None
    if isinstance(launcher_command, str):
        stripped = launcher_command.strip()
        if not stripped:
            return None
        if "\x00" in stripped or _has_control_chars(stripped):
            raise ValueError("launcher_command must not contain NUL or control characters.")
        return stripped
    parts = [str(part) for part in launcher_command]
    if not parts:
        return None
    if any("\x00" in part or _has_control_chars(part) for part in parts):
        raise ValueError("launcher_command must not contain NUL or control characters.")
    return " ".join(shlex.quote(part) for part in parts)


def ensure_tmux_server(
    socket_name: str,
    *,
    config_path: Path | str | None = None,
    tmux_bin: str = DEFAULT_TMUX_BIN,
    runner: RunnerFn = run_argv,
    create_session: str | None = None,
    anchor_label: str | None = None,
    launchctl_bin: str = DEFAULT_LAUNCHCTL_BIN,
    uid: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    anchor_wait_polls: int = DEFAULT_ANCHOR_WAIT_POLLS,
    anchor_wait_interval_s: float = DEFAULT_ANCHOR_WAIT_INTERVAL_S,
    launcher_command: Sequence[str] | str | None = None,
) -> dict[str, Any]:
    """Ensure an isolated tmux server is up under its dedicated TCC anchor job when loaded.

    Mirrors legacy ``host/ensure-tmux.sh``:
    1. Probe server liveness via ``display-message -p '#{pid}'`` (detects 0-session ``tmux -D``).
    2. If down and a dedicated anchor LaunchAgent is loaded, SIGHUP (when running) or kickstart
       it and wait for the server to answer — never spawning a competing server under the caller.
    3. Only when ``create_session`` is requested AND no anchor job is loaded, create a detached
       session with ``MP_PYTHON`` and ``-n menu <claude-select --launcher>``.
    """
    socket = _validate_socket_name(socket_name)
    binary = _validate_tmux_bin(tmux_bin)
    conf = _validate_config_path(config_path, require_exists=True)
    session_to_create = (
        _validate_session_name(create_session)
        if create_session is not None
        else None
    )
    resolved_anchor = _effective_anchor_label(socket, anchor_label)
    resolved_launcher = _resolve_launcher_command(launcher_command)

    live, server_pid, timed_out, probe_result = _probe_server_alive(
        socket,
        tmux_bin=binary,
        runner=runner,
    )
    if live is None or timed_out:
        raise RuntimeError("Timed out probing tmux server.")
    if live:
        return {
            "socket": socket,
            "running": True,
            "created": False,
            "sessions": _list_live_sessions(socket, tmux_bin=binary, runner=runner),
            "session": session_to_create,
            "server_pid": server_pid,
            "anchor_label": resolved_anchor,
            "anchor_loaded": False,
            "returncode": probe_result.returncode,
        }

    anchor_loaded = False
    if resolved_anchor is not None:
        effective_uid = os.getuid() if uid is None else int(uid)
        anchor_loaded, anchor_up, anchor_res = _kick_and_wait_anchor(
            socket,
            anchor_label=resolved_anchor,
            tmux_bin=binary,
            launchctl_bin=launchctl_bin,
            uid=effective_uid,
            runner=runner,
            sleep_fn=sleep_fn,
            wait_polls=anchor_wait_polls,
            wait_interval_s=anchor_wait_interval_s,
        )
        if anchor_up:
            return {
                "socket": socket,
                "running": True,
                "created": False,
                "sessions": _list_live_sessions(socket, tmux_bin=binary, runner=runner),
                "session": session_to_create,
                "anchor_label": resolved_anchor,
                "anchor_loaded": True,
                "returncode": anchor_res.returncode,
            }
        if anchor_loaded:
            # Dedicated anchor job is loaded; never hijack the socket under the caller's anchor.
            return {
                "socket": socket,
                "running": False,
                "created": False,
                "sessions": [],
                "session": session_to_create,
                "anchor_label": resolved_anchor,
                "anchor_loaded": True,
                "returncode": anchor_res.returncode if anchor_res.returncode is not None else 1,
            }

    if session_to_create is None:
        return {
            "socket": socket,
            "running": False,
            "created": False,
            "sessions": [],
            "session": None,
            "anchor_label": resolved_anchor,
            "anchor_loaded": False,
            "returncode": probe_result.returncode,
        }

    create_argv = [binary, "-L", socket]
    if conf is not None:
        create_argv.extend(["-f", str(conf)])
    create_argv.extend(["new-session", "-d", "-s", session_to_create])
    mp_python = _default_mp_python()
    if mp_python:
        create_argv.extend(["-e", f"MP_PYTHON={mp_python}"])
    if resolved_launcher:
        create_argv.extend(["-n", "menu", resolved_launcher])
        if session_to_create == "code":
            # Keep creation and anchoring in one tmux command queue. The
            # packaged configuration starts code at index 0.
            create_argv.extend([
                ";", "run-shell", "-C", "-t", "=code:0",
                "set-option -w -t #{window_id} @launcher 1 ; "
                "set-option -w -t #{window_id} remain-on-exit on",
            ])
    created_result = runner(create_argv)
    if created_result.timed_out:
        raise RuntimeError("Timed out creating initial tmux session.")
    created_ok = created_result.returncode == 0
    return {
        "socket": socket,
        "running": created_ok,
        "created": created_ok,
        "sessions": [session_to_create] if created_ok else [],
        "session": session_to_create,
        "anchor_label": resolved_anchor,
        "anchor_loaded": False,
        "returncode": created_result.returncode,
    }


def _wait_for_server_exit(
    socket_name: str,
    *,
    tmux_bin: str,
    runner: RunnerFn,
    poll_interval_s: float,
    sleep_fn: Callable[[float], None],
    max_wait_polls: int | None = None,
) -> bool:
    """Wait while an existing tmux server holds the socket (or probe times out) so we never race or kill it."""
    polls = 0
    waited = False
    while True:
        live, _, timed_out, _ = _probe_server_alive(socket_name, tmux_bin=tmux_bin, runner=runner)
        if live is False:
            return True
        if not waited:
            reason = "probe timed out" if timed_out or live is None else "owned by another process"
            print(
                f"tmux -L {socket_name} is busy ({reason}); waiting before exec",
                file=sys.stderr,
            )
            waited = True
        if max_wait_polls is not None and polls >= max_wait_polls:
            return False
        polls += 1
        sleep_fn(poll_interval_s)


def _clean_foreground_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    # Record the managed Python interpreter version-agnostically for tmux hooks/bindings
    # and the Go claude-select launcher for the lifetime of the server.
    stable_py = _recordable_python()
    if stable_py:
        env["MP_PYTHON"] = stable_py
    return env


def _exec_foreground_clean(executable: str, argv: Sequence[str]) -> None:
    """Replace current process with tmux foreground server using an environment stripped of TMUX/TMUX_PANE."""
    os.execve(executable, list(argv), _clean_foreground_env())


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mpclaude-tmux-server",
        description="Foreground tmux server launcher and non-destructive ensure wrapper.",
    )
    parser.add_argument(
        "--socket",
        default="claude",
        help="Isolated tmux socket name.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=str(main_config_path()),
        help="tmux configuration file passed via -f (default: tmux.conf from the version-agnostic asset directory).",
    )
    parser.add_argument(
        "--tmux-bin",
        default=DEFAULT_TMUX_BIN,
        help="Path to the tmux executable.",
    )
    parser.add_argument(
        "--ensure-only",
        action="store_true",
        help="Check or initialize the tmux server via ensure_tmux_server and exit.",
    )
    parser.add_argument(
        "--create-session",
        default=None,
        help="Initial detached session name to create with --ensure-only when no anchor job is loaded.",
    )
    parser.add_argument(
        "--anchor-label",
        default=None,
        help="Dedicated launchd anchor label to signal/kickstart before local fallback (default: org.macos-platform.tmux for socket 'claude').",
    )
    parser.add_argument(
        "--launchctl-bin",
        default=DEFAULT_LAUNCHCTL_BIN,
        help="Path to launchctl executable used to probe and signal the dedicated anchor job.",
    )
    parser.add_argument(
        "--launcher-command",
        default=None,
        help="Command run in the initial fallback 'menu' window (default: claude-select --launcher from the asset directory).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved foreground tmux argv without waiting or executing.",
    )
    parser.add_argument(
        "--wait-interval",
        type=float,
        default=5.0,
        help="Seconds between polls when waiting for an already-live server to exit before exec.",
    )
    parser.add_argument(
        "--json",
        dest="emit_json",
        action="store_true",
        help="Emit structured JSON output on stdout for --ensure-only or --dry-run.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: RunnerFn = run_argv,
    exec_fn: ExecFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_wait_polls: int | None = None,
) -> int:
    """CLI entrypoint for `python -m mpclaude.tmux_server`.

    `--config` defaults to `main_config_path()`, the `tmux.conf` under the version-agnostic
    asset link when installed, so every `#{current_file}`-derived path the server records
    survives interpreter upgrades. When `exec_fn` is omitted (default), foreground execution
    uses `os.execve` with a copy of the environment stripped of `TMUX` and `TMUX_PANE` and
    with `MP_PYTHON` set to the version-agnostic spelling of the current interpreter for the
    claude-select launcher. Injected `exec_fn` callables receive `(executable, argv)` for
    isolated testing.
    """
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if isinstance(args.wait_interval, bool) or not math.isfinite(args.wait_interval) or args.wait_interval <= 0:
        print("error: --wait-interval must be a positive finite number", file=sys.stderr)
        return 2

    try:
        if args.ensure_only:
            result = ensure_tmux_server(
                args.socket,
                config_path=args.config,
                tmux_bin=args.tmux_bin,
                runner=runner,
                create_session=args.create_session,
                anchor_label=args.anchor_label,
                launchctl_bin=args.launchctl_bin,
                sleep_fn=sleep_fn,
                launcher_command=args.launcher_command,
            )
            if args.emit_json:
                print(json.dumps(result, sort_keys=True))
            return 0 if result["running"] else 1

        fg_argv = build_tmux_foreground_argv(
            args.socket,
            config_path=args.config,
            tmux_bin=args.tmux_bin,
        )
        if args.dry_run:
            conf_resolved = _validate_config_path(args.config, require_exists=False)
            payload = {
                "socket": args.socket,
                "config": str(conf_resolved) if conf_resolved is not None else None,
                "argv": fg_argv,
            }
            if args.emit_json:
                print(json.dumps(payload, sort_keys=True))
            else:
                print(" ".join(fg_argv))
            return 0

        _validate_config_path(args.config, require_exists=True)
        cleared = _wait_for_server_exit(
            args.socket,
            tmux_bin=args.tmux_bin,
            runner=runner,
            poll_interval_s=args.wait_interval,
            sleep_fn=sleep_fn,
            max_wait_polls=max_wait_polls,
        )
        if not cleared:
            return 1
        actual_exec: ExecFn = _exec_foreground_clean if exec_fn is None else exec_fn
        actual_exec(fg_argv[0], fg_argv)
        return 0
    except Exception as exc:
        if args.emit_json:
            print(json.dumps({"status": "error", "error": type(exc).__name__, "message": str(exc)}, sort_keys=True))
        else:
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
