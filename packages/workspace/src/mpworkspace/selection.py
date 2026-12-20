"""Native tmux selection reclaim for the WebUI split shell (User971/User972 protocol).

claude-select loads a tmux fragment for the WebUI split that turns a web drag into a tmux
copy-mode selection. Before the next keystroke or paste the server must reclaim it: User971
clears the selection, User972 clears it and signals ``wait-for cs-web-selection-<client_pid>``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import re
import threading
from typing import Any

from mpcore.process import ProcessResult, run_argv
from mpcore.tmux import RunnerFn

USER971_SEQ = "\x1b[777;971~"
USER972_SEQ = "\x1b[777;972~"
_NSEL_SGR_RE = re.compile(r"\x1b\[<(\d{1,4});\d+;\d+([Mm])")

__all__ = ["USER971_SEQ", "USER972_SEQ", "NativeSelectionBridge"]


def _text(result: ProcessResult) -> str:
    return result.stdout.decode("utf-8", errors="replace")


class NativeSelectionBridge:
    """Reclaim a tmux copy-mode selection started by a web drag before the next keystroke or paste.

    Active only when the PTY's tmux client registered itself as the WebUI split with selection
    protocol 2 (claude-select loads the matching tmux fragment). User971 clears the selection;
    User972 clears it and signals ``wait-for cs-web-selection-<client_pid>`` as acknowledgement.
    """

    def __init__(
        self,
        *,
        socket_name: str,
        runner: RunnerFn | None = None,
        tmux_bin: str = "tmux",
        ack_timeout_s: float = 2.0,
    ) -> None:
        if not socket_name or "\x00" in socket_name:
            raise ValueError("socket_name must be nonempty without NUL bytes.")
        if isinstance(ack_timeout_s, bool) or not isinstance(ack_timeout_s, (int, float)) or not (
                0 < float(ack_timeout_s) < float("inf")):
            raise ValueError("ack_timeout_s must be a positive finite number.")
        self._socket_name = socket_name
        self._tmux_bin = tmux_bin
        ack_timeout = float(ack_timeout_s)

        def _run_with_ack_timeout(argv: Sequence[str]) -> ProcessResult:
            return run_argv(argv, timeout=ack_timeout)

        self._runner: RunnerFn = runner if runner is not None else _run_with_ack_timeout
        self._lock = threading.Lock()
        self._phase: str | None = None
        self._target_pid: int | None = None
        self._ack_failed = False

    @property
    def phase(self) -> str | None:
        """Return the drag phase: None, 'drag', or 'released'."""
        with self._lock:
            return self._phase

    @property
    def target_pid(self) -> int | None:
        """Return the registered tmux client PID this bridge acts for, if any."""
        with self._lock:
            return self._target_pid

    def find_client(self, pty_pid: int) -> bool:
        """Bind to the PTY's tmux client only when it registered the web split selection protocol."""
        fmt = "#{client_tty} #{client_pid}\t#{@cs_web_split}\t#{@cs_web_selection_protocol}"
        res = self._runner([self._tmux_bin, "-N", "-L", self._socket_name, "list-clients", "-F", fmt])
        found = None
        if not res.timed_out and res.returncode == 0:
            for row in _text(res).splitlines():
                fields = row.split("\t")
                if len(fields) == 3 and fields[0] == fields[1] and fields[2] == "2" and fields[0].endswith(f" {pty_pid}"):
                    found = int(pty_pid)
                    break
        with self._lock:
            if found != self._target_pid:
                self._ack_failed = False
            self._target_pid = found
        return found is not None

    def observe_input(self, data: str) -> str:
        """Insert User971 before the first non-gesture byte after a left drag, within one frame."""
        with self._lock:
            if not data or self._target_pid is None:
                return data
            phase = self._phase
            parts: list[str] = []
            pos = 0
            for match in _NSEL_SGR_RE.finditer(data):
                if match.start() > pos:
                    if phase:
                        parts.append(USER971_SEQ)
                        phase = None
                    parts.append(data[pos:match.start()])
                button, final = int(match.group(1)), match.group(2)
                left = not (button & 195)
                drag = left and bool(button & 32) and final == "M"
                release = left and final == "m"
                wheel = button in (64, 65) and final == "M"
                if phase and not (phase == "drag" and (drag or release or wheel)):
                    parts.append(USER971_SEQ)
                    phase = None
                if drag:
                    phase = "drag"
                elif release and phase == "drag":
                    phase = "released"
                parts.append(match.group(0))
                pos = match.end()
            if pos < len(data):
                if phase:
                    parts.append(USER971_SEQ)
                    phase = None
                parts.append(data[pos:])
            self._phase = phase
            return "".join(parts)

    def release_sequence(self, *, force: bool = False) -> str | None:
        """Return User971 and reset the phase when a selection is pending (or always when forced)."""
        with self._lock:
            if self._target_pid is None or (self._phase is None and not force):
                return None
            self._phase = None
            return USER971_SEQ

    def needs_ack(self) -> bool:
        """Report whether a paste must first reclaim a pending selection."""
        with self._lock:
            return self._target_pid is not None and self._phase is not None

    def ack_release(self, write_fn: Callable[[str], Any]) -> bool:
        """Send User972 and wait for the tmux acknowledgement; a failure disables later ack attempts."""
        with self._lock:
            pid = self._target_pid
            failed = self._ack_failed
            self._phase = None
        if pid is None:
            return True
        ok = False
        if not failed:
            write_fn(USER972_SEQ)
            res = self._runner([self._tmux_bin, "-N", "-L", self._socket_name, "wait-for", f"cs-web-selection-{pid}"])
            ok = not res.timed_out and res.returncode == 0
        if not ok:
            with self._lock:
                self._ack_failed = True
            write_fn(USER971_SEQ)
        return ok
