"""Session-wide host-safety guard for the platform test suite.

A test that reaches a real runner must never signal, restart or reconfigure the live host. Inside the
pytest process this guard refuses, before anything executes:

- ``os.kill`` / ``os.killpg`` on processes that already existed when the test session started.
  Signal 0 (existence probe) and the pytest process itself are allowed; processes the tests spawn,
  including daemons such as a private tmux server, start later and stay signallable.
- subprocess launches (``subprocess``, ``asyncio`` subprocesses, ``os.system``) of killall, pkill,
  kill, sudo, open, osascript, tccutil, mutating launchctl / brew / docker / defaults / pmset /
  networksetup / scutil verbs, LaunchServices registration, and tmux commands addressed to the live
  ``claude`` socket or to an implicit server.

Set ``MP_TEST_HOST_GUARD=off`` to disable it for a deliberate manual run.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
import types
from typing import Any

import pytest

_SESSION_START = time.time()
# A shell inside the live tmux server carries the name of its launchd job. Programs the tests start would
# inherit it, find no server on their private socket and restart the live one.
for _name in [name for name in os.environ if name.startswith("MPCLAUDE_")]:
    del os.environ[_name]
_REAL_KILL = os.kill
_REAL_KILLPG = os.killpg
_REAL_POPEN_INIT = subprocess.Popen.__init__
_REAL_SYSTEM = os.system


class HostSafetyError(RuntimeError):
    """A test tried to act on the live host instead of an injected fake or a test-owned process."""


_ALWAYS_DENY = {"killall", "pkill", "kill", "sudo", "doas", "open", "osascript", "tccutil",
                "shutdown", "reboot", "halt"}
_LAUNCHCTL_MUTATING = {"bootout", "bootstrap", "kickstart", "kill", "enable", "disable", "load", "unload",
                       "remove", "start", "stop", "submit", "asuser", "bsexec", "setenv", "unsetenv",
                       "config", "reboot", "attach"}
_BREW_MUTATING = {"install", "uninstall", "remove", "rm", "reinstall", "upgrade", "update", "cleanup",
                  "autoremove", "tap", "untap", "link", "unlink", "pin", "unpin", "services",
                  "postinstall", "migrate"}
_DOCKER_SUBCOMMANDS = {"version", "info", "inspect", "images", "ps", "context", "image", "compose", "buildx",
                       "container", "volume", "network", "system", "builder", "rm", "rmi", "run", "exec",
                       "start", "stop", "restart", "kill", "create", "pull", "push", "build", "tag", "logs",
                       "cp", "commit", "save", "load", "login", "logout", "pause", "unpause", "update",
                       "rename", "attach", "wait", "prune", "top", "port", "stats", "events", "history"}
_DOCKER_READ_ONLY = {"version", "info", "inspect", "images", "ps", "logs", "top", "port", "stats", "events",
                     "history"}
_DOCKER_READ_ONLY_NESTED = {"context": {"show", "ls", "inspect"}, "image": {"inspect", "ls", "history"},
                            "container": {"inspect", "ls", "logs", "top", "port"},
                            "buildx": {"version", "ls", "inspect"}, "system": {"info", "df"},
                            "volume": {"ls", "inspect"}, "network": {"ls", "inspect"}, "builder": {"ls"}}
_COMPOSE_SUBCOMMANDS = {"config", "version", "ls", "ps", "images", "logs", "top", "port", "events", "up",
                        "down", "pull", "build", "run", "exec", "rm", "stop", "start", "restart", "kill",
                        "create", "push", "pause", "unpause", "cp", "wait", "watch", "attach", "scale",
                        "stats", "commit", "export", "volumes"}
_COMPOSE_READ_ONLY = {"config", "version", "ls", "ps", "images", "logs", "top", "port", "events"}
_SHELL_OPERATORS = {";", "&&", "||", "|", "&", "(", ")"}
_PREFIX_WORDS = {"env", "exec", "nohup", "nice", "command", "time", "caffeinate"}


def _enabled() -> bool:
    return os.environ.get("MP_TEST_HOST_GUARD", "on").lower() not in {"0", "off", "false", "no"}


def _process_age_seconds(pid: int) -> float | None:
    """Elapsed seconds since ``pid`` started (``ps -o etime``), or None when it is gone or unreadable."""
    try:
        out = subprocess.run(["/bin/ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    days = 0
    if "-" in out:
        head, out = out.split("-", 1)
        days = int(head)
    fields = [int(part) for part in out.split(":")]
    while len(fields) < 3:
        fields.insert(0, 0)
    hours, minutes, seconds = fields[-3:]
    return float(days * 86400 + hours * 3600 + minutes * 60 + seconds)


def _check_signal_target(pid: int, sig: int, what: str) -> None:
    if not _enabled() or sig == 0 or pid == os.getpid():
        return
    if pid in (0, -1):
        raise HostSafetyError(f"{what}({pid}, {sig}) would signal a whole process group or every process")
    target = abs(pid)
    age = _process_age_seconds(target)
    if age is None:
        return
    if age > (time.time() - _SESSION_START) + 1.0:
        raise HostSafetyError(
            f"refusing {what}({pid}, {sig}): process {target} predates this test session, so it is a live "
            "host process; inject a fake runner or signal only processes the test started")


def _guarded_kill(pid: int, sig: int) -> None:
    _check_signal_target(pid, sig, "os.kill")
    _REAL_KILL(pid, sig)


def _guarded_killpg(pgid: int, sig: int) -> None:
    _check_signal_target(pgid, sig, "os.killpg")
    _REAL_KILLPG(pgid, sig)


def _segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _SHELL_OPERATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _strip_prefix(segment: list[str]) -> list[str]:
    """Drop leading ``NAME=value`` assignments and wrapper words (env, exec, nohup, ...) with their options."""
    index = 0
    while index < len(segment):
        word = segment[index]
        name, eq, _ = word.partition("=")
        if eq and name.isidentifier():
            index += 1
            continue
        if os.path.basename(word) in _PREFIX_WORDS:
            index += 1
            while index < len(segment) and segment[index].startswith("-"):
                index += 1
            continue
        break
    return segment[index:]


def _first_word(args: list[str], known: set[str] | None = None) -> tuple[str | None, list[str]]:
    for index, word in enumerate(args):
        if word.startswith("-"):
            continue
        if known is None or word in known:
            return word, args[index + 1:]
    return None, []


def _docker_reason(args: list[str]) -> str | None:
    sub, rest = _first_word(args, _DOCKER_SUBCOMMANDS)
    if sub is None or sub in _DOCKER_READ_ONLY:
        return None
    if sub == "compose":
        compose_sub, _ = _first_word(rest, _COMPOSE_SUBCOMMANDS)
        if compose_sub is None or compose_sub in _COMPOSE_READ_ONLY:
            return None
        return f"docker compose {compose_sub}"
    nested = _DOCKER_READ_ONLY_NESTED.get(sub)
    if nested is not None:
        child, _ = _first_word(rest)
        if child is None or child in nested:
            return None
        return f"docker {sub} {child}"
    return f"docker {sub}"


def _tmux_reason(args: list[str], env: dict[str, str]) -> str | None:
    if "-V" in args:
        return None
    for index, word in enumerate(args):
        if word == "-L" and index + 1 < len(args) and args[index + 1] == "claude":
            return "tmux -L claude (the live server)"
        if word.startswith("-L") and word[2:] == "claude":
            return "tmux -L claude (the live server)"
    explicit = any(word == "-S" or word == "-L" or word.startswith(("-S", "-L")) for word in args)
    if explicit:
        return None
    if env.get("TMUX"):
        return "tmux without -S/-L inside a tmux client (would reach the live server)"
    if not env.get("TMUX_TMPDIR"):
        return "tmux without -S/-L or a private TMUX_TMPDIR (implicit default server)"
    return None


def _segment_reason(segment: list[str], env: dict[str, str]) -> str | None:
    words = _strip_prefix(segment)
    if not words:
        return None
    command = os.path.basename(words[0])
    args = words[1:]
    if command in _ALWAYS_DENY:
        return command
    if command == "launchctl":
        verb, _ = _first_word(args)
        return f"launchctl {verb}" if verb in _LAUNCHCTL_MUTATING else None
    if command == "brew":
        verb, rest = _first_word(args)
        if verb in _BREW_MUTATING:
            return f"brew {verb}"
        if verb == "bundle":
            sub, _ = _first_word(rest)
            return None if sub in {"dump", "check", "list"} else f"brew bundle {sub or 'install'}"
        return None
    if command == "docker":
        return _docker_reason(args)
    if command == "tmux":
        return _tmux_reason(args, env)
    if command == "lsregister":
        return None if "-dump" in args else "lsregister (LaunchServices registration)"
    if command == "defaults":
        verb, _ = _first_word(args)
        return f"defaults {verb}" if verb in {"write", "delete", "rename", "import"} else None
    if command == "pmset":
        return None if "-g" in args else "pmset"
    if command == "networksetup":
        return "networksetup" if any(word.startswith("-set") for word in args) else None
    if command == "scutil":
        return "scutil --set" if "--set" in args else None
    return None


def denial_reason(args: Any, *, shell: bool = False, env: dict[str, str] | None = None) -> str | None:
    """Why launching ``args`` from a test would act on the live host, or None when it is allowed."""
    effective_env = dict(os.environ if env is None else env)
    if isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        if shell:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            try:
                tokens = list(lexer)
            except ValueError:
                tokens = text.replace(";", " ; ").replace("&", " & ").replace("|", " | ").split()
        else:
            tokens = [text]
    else:
        tokens = [os.fsdecode(arg) for arg in args]
    for segment in _segments(tokens):
        reason = _segment_reason(segment, effective_env)
        if reason is not None:
            return reason
    return None


def _guarded_popen_init(self: subprocess.Popen, args: Any, *pargs: Any, **kwargs: Any) -> None:
    if _enabled():
        shell = bool(kwargs.get("shell", False)) or (len(pargs) >= 8 and bool(pargs[7]))
        reason = denial_reason(args, shell=shell, env=kwargs.get("env"))
        if reason is not None:
            raise HostSafetyError(
                f"refusing to launch {reason!r} from a test: it would act on the live host; inject a fake runner")
    _REAL_POPEN_INIT(self, args, *pargs, **kwargs)


def _guarded_system(command: str) -> int:
    if _enabled():
        reason = denial_reason(command, shell=True)
        if reason is not None:
            raise HostSafetyError(f"refusing os.system({reason!r}) from a test: it would act on the live host")
    return _REAL_SYSTEM(command)


def pytest_configure(config: Any) -> None:
    os.kill = _guarded_kill
    os.killpg = _guarded_killpg
    os.system = _guarded_system
    subprocess.Popen.__init__ = _guarded_popen_init  # type: ignore[method-assign]


@pytest.fixture
def host_guard() -> types.SimpleNamespace:
    """Expose the guard's classifier and error type to the guard's own tests."""
    return types.SimpleNamespace(denial_reason=denial_reason, error=HostSafetyError)


def pytest_unconfigure(config: Any) -> None:
    os.kill = _REAL_KILL
    os.killpg = _REAL_KILLPG
    os.system = _REAL_SYSTEM
    subprocess.Popen.__init__ = _REAL_POPEN_INIT  # type: ignore[method-assign]
