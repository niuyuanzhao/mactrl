"""Desktop banner leg of the bell: post a macOS notification only on the machine the user is at.

The phone push is unconditional; this adds a native banner when the single tmux client of the
Claude session is a local terminal, or the workspace web terminal opened on a loopback entrance.
Every uncertain case abstains: a missed banner is an accepted failure, a banner on an empty desk
is not. The decision table lives in the pure ``classify_client`` and ``pick_notify_target``.

Process ancestry decides the client source (web / ssh / tty); tmux ``client_flags`` "focused" is
not used because it stays set without focus events. The banner text is passed to ``osascript``
as argv items, never interpolated into AppleScript source.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import logging
import os
from typing import Any, Literal

from mpcore.process import ProcessResult, run_argv

_LOG = logging.getLogger(__name__)

ANCESTRY_MAX_HOPS = 24
DEFAULT_NOTIFIER = ("osascript",)
DEFAULT_PS = ("ps", "-axo", "pid=,ppid=,comm=")
_APPLESCRIPT = (
    "-e", "on run argv",
    "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
    "-e", "end run",
)
_TTY_ANCESTORS = ("login", "Terminal", "iTerm2", "WezTerm", "Alacritty", "kitty", "Ghostty")

ClientKind = Literal["web", "ssh", "tty", "unknown"]
Runner = Callable[..., ProcessResult]
PresenceFn = Callable[[], Sequence[str | None]]


def parse_ps_table(text: str) -> dict[int, tuple[int, str]]:
    """Parse ``ps -axo pid=,ppid=,comm=`` into {pid: (ppid, comm)}; comm may contain spaces."""
    table: dict[int, tuple[int, str]] = {}
    for line in (text or "").splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            table[int(parts[0])] = (int(parts[1]), parts[2].strip())
        except ValueError:
            continue
    return table


def classify_client(pid: int, table: dict[int, tuple[int, str]], self_pid: int) -> tuple[ClientKind, str]:
    """Walk the parent chain of a tmux client: workspace server = web, sshd = ssh, terminal app = tty."""
    seen: set[int] = set()
    cur = pid
    for hops in range(ANCESTRY_MAX_HOPS):
        if cur in seen:
            return "unknown", f"cycle at pid {cur} after {hops} hops"
        seen.add(cur)
        entry = table.get(cur)
        if not entry:
            return "unknown", f"pid {cur} not in table after {hops} hops"
        ppid, comm = entry
        if ppid == self_pid or cur == self_pid:
            return "web", f"server pid {self_pid} in ancestry"
        base = comm.rsplit("/", 1)[-1]
        if base == "sshd" or base.startswith("sshd-"):
            return "ssh", comm
        if base in _TTY_ANCESTORS or any(base.startswith(name) for name in _TTY_ANCESTORS):
            return "tty", comm
        if ppid <= 1:
            return "unknown", f"reached init via {comm}"
        cur = ppid
    return "unknown", f"exceeded {ANCESTRY_MAX_HOPS} hops"


def pick_notify_target(kind: str, entrance: str | None, n_ws_clients: int) -> tuple[Literal["mac"] | None, str]:
    """Decide where the banner goes.

    tty -> mac; web with exactly one terminal WebSocket on the loopback entrance -> mac; web on the
    serve entrance (the phone, already pushed), with zero or several sockets, ssh, and anything
    unclassified -> no banner.
    """
    if kind == "tty":
        return "mac", "local terminal"
    if kind == "web":
        if n_ws_clients != 1:
            return None, f"{n_ws_clients} live ws clients"
        if entrance == "serve":
            return None, "serve entrance (phone already pushed)"
        if entrance == "local":
            return "mac", "web on loopback entrance"
        return None, f"unknown entrance {entrance!r}"
    if kind == "ssh":
        return None, "ssh client (remote desktop notify not implemented)"
    return None, f"unclassified client ({kind})"


def _text(result: ProcessResult) -> str:
    return result.stdout.decode("utf-8", errors="replace")


class DesktopNotifier:
    """Decide the banner target from tmux + process ancestry and post it with the configured notifier."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        tmux_socket: str = "claude",
        tmux_session: str = "code",
        tmux_bin: str = "tmux",
        ps_command: Sequence[str] = DEFAULT_PS,
        notifier_command: Sequence[str] = DEFAULT_NOTIFIER,
        terminal_presence: PresenceFn | None = None,
        runner: Runner | None = None,
        self_pid: Callable[[], int] = os.getpid,
    ) -> None:
        if not notifier_command or not ps_command:
            raise ValueError("notifier_command and ps_command must be non-empty argv lists.")
        self.enabled = bool(enabled)
        self._socket = tmux_socket
        self._session = tmux_session
        self._tmux = tmux_bin
        self._ps = list(ps_command)
        self._notifier = list(notifier_command)
        self._presence = terminal_presence
        self._run = runner or run_argv
        self._self_pid = self_pid

    def set_terminal_presence(self, presence: PresenceFn) -> None:
        """Wire the provider returning the entrance ('local' or 'serve') of each live terminal WebSocket."""
        self._presence = presence

    def focus_target(self) -> tuple[Literal["mac"] | None, str]:
        """Return (target, reason); any missing fact abstains."""
        clients = self._run([self._tmux, "-L", self._socket, "list-clients", "-t", self._session, "-F", "#{client_pid}"], timeout=3.0)
        if clients.timed_out or clients.returncode != 0 or not _text(clients).strip():
            return None, "no tmux client"
        pids = [p for p in _text(clients).split() if p.isdigit()]
        if len(pids) != 1:
            return None, f"{len(pids)} tmux clients"
        snapshot = self._run(self._ps, timeout=3.0)
        if snapshot.timed_out or snapshot.returncode != 0 or not _text(snapshot):
            return None, "ps snapshot failed"
        kind, detail = classify_client(int(pids[0]), parse_ps_table(_text(snapshot)), self._self_pid())
        entrances: list[str | None] = []
        if kind == "web":
            if self._presence is None:
                return None, f"terminal presence is not wired [{kind}: {detail}]"
            entrances = list(self._presence())
        target, why = pick_notify_target(kind, entrances[0] if len(entrances) == 1 else None, len(entrances))
        return target, f"{why} [{kind}: {detail}]"

    def notify(self, title: str, body: str) -> bool:
        """Post one banner; text travels as argv items. Return True when the notifier exited 0."""
        result = self._run([*self._notifier, *_APPLESCRIPT, "--", body, title], timeout=8.0)
        ok = not result.timed_out and result.returncode == 0
        if not ok:
            err = result.stderr.decode("utf-8", errors="replace").strip()[:120]
            _LOG.warning("Desktop banner failed rc=%s timed_out=%s %s", result.returncode, result.timed_out, err)
        return ok

    def dispatch(self, title: str, body: str) -> dict[str, Any]:
        """Decide and post; log the outcome either way. Blocking: run off the event loop."""
        if not self.enabled:
            return {"target": None, "reason": "disabled", "delivered": False}
        try:
            target, reason = self.focus_target()
            delivered = self.notify(title, body) if target == "mac" else False
        except OSError as exc:
            _LOG.warning("Desktop banner skipped: %s: %s", type(exc).__name__, exc)
            return {"target": None, "reason": f"{type(exc).__name__}: {exc}", "delivered": False}
        if target == "mac":
            _LOG.info("Desktop banner posted (exit 0 = %s): %s", delivered, reason)
        else:
            _LOG.info("Desktop banner skipped: %s", reason)
        return {"target": target, "reason": reason, "delivered": delivered}
