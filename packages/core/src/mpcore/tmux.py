"""Typed argv-only tmux target and client wrapper."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from mpcore.process import ProcessResult, run_argv

RunnerFn = Callable[[Sequence[str]], ProcessResult]
OptionScope = Literal["session", "window", "pane"]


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

    socket: str
    session: str | None = None
    window: str | None = None
    pane: str | None = None
    client: str | None = None

    @field_validator("socket")
    @classmethod
    def _validate_socket(cls, value: str) -> str:
        return _check_non_empty(value, "socket")

    @field_validator("session", "window", "pane", "client")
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
    ) -> None:
        self._target = target
        self._runner: RunnerFn = runner if runner is not None else run_argv
        self._tmux_bin = _check_non_empty(tmux_bin, "tmux_bin")

    @property
    def target(self) -> TmuxTarget:
        return self._target

    def _base_argv(self) -> list[str]:
        return [self._tmux_bin, "-L", self._target.socket]

    def _option_scope_args(self, scope: OptionScope) -> list[str]:
        if scope == "session":
            if self._target.session is None:
                raise ValueError("session option requires TmuxTarget.session")
            return ["-t", _normalize_session_target(self._target.session)]
        if scope == "window":
            win_ref = _resolve_window_target(self._target)
            if win_ref is None:
                raise ValueError("window option requires TmuxTarget.window")
            return ["-w", "-t", win_ref]
        if scope == "pane":
            pane_ref = _resolve_pane_target(self._target)
            if pane_ref is None:
                raise ValueError("pane option requires TmuxTarget.pane")
            return ["-p", "-t", pane_ref]
        raise ValueError(f"unsupported option scope: {scope!r}")

    def list_windows(self, *, fmt: str | None = None) -> ProcessResult:
        argv = self._base_argv() + ["list-windows"]
        if self._target.session is not None:
            argv.extend(["-t", _normalize_session_target(self._target.session)])
        if fmt is not None:
            argv.extend(["-F", _escape_tmux_arg(fmt, "fmt", allow_empty=False)])
        return self._runner(argv)

    def list_panes(self, *, fmt: str | None = None) -> ProcessResult:
        argv = self._base_argv() + ["list-panes"]
        win_ref = _resolve_window_target(self._target)
        if win_ref is not None:
            argv.extend(["-t", win_ref])
        elif self._target.session is not None:
            argv.extend(["-t", _normalize_session_target(self._target.session)])
        if fmt is not None:
            argv.extend(["-F", _escape_tmux_arg(fmt, "fmt", allow_empty=False)])
        return self._runner(argv)

    def get_option(self, option: str, *, scope: OptionScope = "session") -> ProcessResult:
        opt = _escape_tmux_arg(option, "option", allow_empty=False)
        argv = self._base_argv() + ["show-option", "-v", *self._option_scope_args(scope), opt]
        return self._runner(argv)

    def set_option(
        self,
        option: str,
        value: str,
        *,
        scope: OptionScope = "session",
    ) -> ProcessResult:
        opt = _escape_tmux_arg(option, "option", allow_empty=False)
        val = _escape_tmux_arg(value, "value", allow_empty=True)
        argv = self._base_argv() + [
            "set-option",
            *self._option_scope_args(scope),
            opt,
            val,
        ]
        return self._runner(argv)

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
        return self._runner(argv)

    def display_message(self, fmt: str) -> ProcessResult:
        text = _escape_tmux_arg(fmt, "fmt", allow_empty=False)
        argv = self._base_argv() + ["display-message", "-p"]
        if self._target.client is not None:
            argv.extend(["-c", self._target.client])
        target_ref = _resolve_pane_target(self._target) or _resolve_window_target(self._target)
        if target_ref is None and self._target.session is not None:
            target_ref = _normalize_session_target(self._target.session)
        if target_ref is not None:
            argv.extend(["-t", target_ref])
        argv.extend(["--", text])
        return self._runner(argv)
