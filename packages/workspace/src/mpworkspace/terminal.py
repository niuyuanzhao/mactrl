"""Workspace terminal leases."""

from __future__ import annotations

from collections.abc import Callable
from functools import cached_property
from typing import Any, Literal

from mpcore.lease import ExclusiveLease, LeaseGrant, LeaseState
from mpcore.tmux import RunnerFn, TmuxClient, TmuxTarget
from mpworkspace.config import WorkspaceConfig

TerminalChannel = Literal["main", "sys"]


class TerminalService:
    """Manage single-writer terminal leases."""

    def __init__(
        self,
        config: WorkspaceConfig,
        *,
        tmux_client: TmuxClient | None = None,
        tmux_runner: RunnerFn | None = None,
    ) -> None:
        self._config = config
        self.main_lease = ExclusiveLease()
        self.sys_lease = ExclusiveLease()
        self._tmux_socket = config.tmux_socket
        self._tmux_client = tmux_client
        self._tmux_runner = tmux_runner

    @cached_property
    def tmux_client(self) -> TmuxClient:
        """Return the injected client or bind a client without running tmux."""
        if self._tmux_client is not None:
            return self._tmux_client
        return TmuxClient(TmuxTarget(socket=self._tmux_socket), runner=self._tmux_runner)

    def _lease(self, channel: TerminalChannel) -> ExclusiveLease:
        if channel == "main":
            return self.main_lease
        if channel == "sys":
            return self.sys_lease
        raise ValueError("Unsupported terminal channel.")

    def connect(
        self,
        channel: TerminalChannel,
        client_id: str,
        *,
        passive: bool = False,
        metadata: dict[str, Any] | None = None,
        on_evict: Callable[[LeaseGrant], None] | None = None,
    ) -> tuple[LeaseGrant, LeaseGrant | None]:
        """Acquire a channel lease without attaching transport; notify any displaced grant."""
        return self._lease(channel).acquire(
            client_id,
            passive=passive,
            metadata=metadata,
            on_evict=on_evict,
        )

    def attach(self, channel: TerminalChannel, client_id: str, generation: int) -> None:
        """Provide a no-op transport hook called by the app after a lease grant."""

    def verify_owner(self, channel: TerminalChannel, client_id: str, generation: int) -> bool:
        """Check that this client and generation still hold the channel lease."""
        return self._lease(channel).verify(client_id, generation)

    def disconnect(self, channel: TerminalChannel, client_id: str, generation: int) -> bool:
        """Release the channel lease only when the supplied grant is still current."""
        return self._lease(channel).release(client_id, generation)

    def lease_snapshot(self, channel: TerminalChannel) -> LeaseState:
        """Return a consistent snapshot of the channel's holder and generation."""
        return self._lease(channel).snapshot()
