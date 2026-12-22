"""Typed argv-only tmux target and client wrapper."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from mpcore.process import ProcessResult, run_argv

RunnerFn = Callable[[Sequence[str]], ProcessResult]


def _check_no_nul(value: str, field: str) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(f"{field} must be a string without NUL bytes")
    return value


def _check_non_empty(value: str, field: str) -> str:
    text = _check_no_nul(value, field)
    if not text:
        raise ValueError(f"{field} must be a non-empty string without NUL bytes")
    return text


class TmuxTarget(BaseModel):
    """Typed tmux addressing tuple separating socket, target, and client contexts."""

    model_config = ConfigDict(frozen=True)

    socket: str | None = None
    session: str | None = None
    window: str | None = None
    pane: str | None = None
    client: str | None = None
    socket_path: str | None = None

    @model_validator(mode="after")
    def _validate_address(self) -> TmuxTarget:
        if self.socket is None and self.socket_path is None:
            raise ValueError("Specify a tmux socket name or path")
        return self

    @field_validator("socket", "socket_path", "session", "window", "pane", "client")
    @classmethod
    def _validate_optional(cls, value: str | None) -> str | None:
        if value is not None:
            return _check_non_empty(value, "target field")
        return value


def _escape_tmux_arg(value: str, field: str, *, allow_empty: bool = True) -> str:
    text = _check_no_nul(value, field) if allow_empty else _check_non_empty(value, field)
    if text == ";" or text.endswith(";"):
        return f"{text[:-1]}\\;"
    return text


def _normalize_session_target(session: str) -> str:
    clean = _check_non_empty(session, "session")
    return clean if clean.endswith(":") else f"{clean}:"


def _resolve_window_target(target: TmuxTarget) -> str | None:
    if target.window is None:
        return None
    if target.session is not None and not target.window.startswith("@") and ":" not in target.window:
        return f"{_normalize_session_target(target.session)}{target.window}"
    return target.window


def _resolve_pane_target(target: TmuxTarget) -> str | None:
    if target.pane is None:
        return None
    if target.pane.startswith("%") or "." in target.pane or ":" in target.pane:
        return target.pane
    window_ref = _resolve_window_target(target)
    if window_ref is not None:
        return f"{window_ref}.{target.pane}"
    if target.session is not None:
        return f"{_normalize_session_target(target.session)}.{target.pane}"
    return target.pane


class TmuxClient:
    """Argv-only tmux wrapper honoring -c client vs -t target and trailing-colon session rules."""

    def __init__(
        self,
        target: TmuxTarget,
        *,
        runner: RunnerFn | None = None,
        tmux_bin: str = "tmux",
        timeout: float = 30.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._target = target
        self._runner = runner
        self._tmux_bin = _check_non_empty(tmux_bin, "tmux_bin")
        self._timeout = timeout
        self._env = dict(env) if env is not None else None

    @property
    def target(self) -> TmuxTarget:
        """Return this client's immutable target."""
        return self._target

    def _base_argv(self) -> list[str]:
        if self._target.socket_path is not None:
            return [self._tmux_bin, "-S", self._target.socket_path]
        assert self._target.socket is not None
        return [self._tmux_bin, "-L", self._target.socket]

    def _run(self, argv: Sequence[str], *, server_only: bool = False) -> ProcessResult:
        if self._runner is not None:
            return self._runner(argv)
        env = self._env
        if server_only:
            env = dict(os.environ if env is None else env)
            env.pop("TMUX", None)
            env.pop("TMUX_PANE", None)
        return run_argv(argv, timeout=self._timeout, env=env)

    def send_keys(self, *keys: str, literal: bool = False) -> ProcessResult:
        if not keys:
            raise ValueError("send_keys requires at least one key argument")
        pane_ref = _resolve_pane_target(self._target)
        if pane_ref is None:
            raise ValueError("send_keys requires TmuxTarget.pane")
        argv = self._base_argv() + ["send-keys", "-t", pane_ref]
        if literal:
            argv.append("-l")
        argv.append("--")
        for key in keys:
            argv.append(_escape_tmux_arg(key, "key", allow_empty=True))
        return self._run(argv)

    def display_message(self, fmt: str, *, server_only: bool = False) -> ProcessResult:
        """Render a tmux format, optionally ignoring pane and client context for server probes."""
        text = _escape_tmux_arg(fmt, "fmt", allow_empty=False)
        argv = self._base_argv() + ["display-message", "-p"]
        if not server_only:
            if self._target.client is not None:
                argv.extend(["-c", _escape_tmux_arg(self._target.client, "client")])
            target_ref = _resolve_pane_target(self._target) or _resolve_window_target(self._target)
            if target_ref is None and self._target.session is not None:
                target_ref = _normalize_session_target(self._target.session)
            if target_ref is not None:
                argv.extend(["-t", _escape_tmux_arg(target_ref, "target")])
        argv.extend(["--", text])
        return self._run(argv, server_only=server_only)

    def probe_server_pid(self) -> TmuxServerProbe:
        """Observe whether this socket answers, even if the server has no sessions."""
        result = self.display_message("#{pid}", server_only=True)
        if result.timed_out:
            return TmuxServerProbe("timeout", None, result)
        if result.returncode != 0:
            return TmuxServerProbe("absent", None, result)
        raw = result.stdout.strip()
        pid = int(raw) if raw.isdigit() and len(raw) <= 10 else 0
        return TmuxServerProbe("alive", pid if 0 < pid <= 2**31 - 1 else None, result)


@dataclass(frozen=True)
class TmuxServerProbe:
    """Server answer, absence, or timeout; an invalid PID is never published."""

    status: Literal["alive", "absent", "timeout"]
    pid: int | None
    result: ProcessResult


def probe_server_pid(
    target: TmuxTarget, *, runner: RunnerFn | None = None, tmux_bin: str = "tmux",
    timeout: float = 2.0, env: Mapping[str, str] | None = None,
) -> TmuxServerProbe:
    """Probe the addressed server without using the ambient tmux client or pane."""
    return TmuxClient(target, runner=runner, tmux_bin=tmux_bin, timeout=timeout, env=env).probe_server_pid()
