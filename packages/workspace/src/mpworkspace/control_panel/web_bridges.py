"""Read bridge account status and relay the explicit Gemini Web login job."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import os
import signal
import subprocess
import time
from typing import Any

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.process import ProcessResult, run_argv
from mpworkspace.control_panel.common import MSG, PanelReply, fail, ok
from mpworkspace.control_panel.upstream import AdminClient, ClientFactory
from mpworkspace.proxy.admin_session import WebAdminProfile, WebAdminSession, needs_relogin

_ACCOUNTS_PATH = "/api/accounts"
_STATES = frozenset({"ready", "initializing", "cooldown", "auth_required", "unavailable", "disabled"})
_PHASES = frozenset({"starting", "helper_ready", "waiting_login", "importing", "verifying", "cleanup"})
# The cancel route stays within the frontend's 75 s budget: grace, reap, then one sweep.
_STOP_GRACE_S = 32.0
_REAP_S = 2.0
_SWEEP_S = 35.0
_LINE_LIMIT = 16 * 1024
_SWEEP_ERRORS = frozenset({"cleanup_failed", "leftover_helper"})


@dataclass(frozen=True)
class BridgeSpec:
    id: str
    label: str
    url: str
    profile: WebAdminProfile
    account_id_key: str
    label_key: str


def _account_row(item: object, spec: BridgeSpec) -> dict[str, Any]:
    if not isinstance(item, dict) or not isinstance(item.get(spec.account_id_key), str):
        raise ValueError("Invalid bridge account row.")
    account_id = item[spec.account_id_key]
    state = item.get("state")
    if not account_id or not isinstance(state, str) or not state:
        raise ValueError("Missing bridge account identity or state.")
    label = item.get(spec.label_key)
    if item.get("enabled") is False:
        state = "disabled"
    elif spec.id == "a2a" and state == "busy":
        state = "ready"
    elif state not in _STATES:
        state = "unavailable"
    return {
        "id": account_id, "label": label if isinstance(label, str) and label else account_id,
        "state": state, "needs_login": state == "auth_required",
        "detail": MSG.message(f"web_bridges.account.{state}"),
    }


def _login_status(state: str = "idle", **fields: Any) -> dict[str, Any]:
    return {"state": state, "phase": None, "message": "", "started_at": None, "finished_at": None, **fields}


def _child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "DOCKER_DATA_ROOT"}


def _decode_event(line: bytes) -> dict[str, Any]:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


class WebBridge:
    """A bounded accounts read over the same admin session protocol as the control-panel proxies."""

    def __init__(self, spec: BridgeSpec, broker: CredentialBroker, *, refs: tuple[SecretRef | None, SecretRef | None],
                 client_factory: ClientFactory, timeout_s: float) -> None:
        self.spec = spec
        self._admin = AdminClient(spec.url, client_factory=client_factory)
        self._auth_client = client_factory()
        self._session = WebAdminSession(spec.url, broker, profile=spec.profile, username_ref=refs[0],
                                        password_ref=refs[1], client=self._auth_client)
        self._timeout = timeout_s

    async def _get_accounts(self, token: str) -> list[dict[str, Any]]:
        for attempt in range(2):
            response = await self._admin.request(_ACCOUNTS_PATH, timeout=self._timeout, headers={
                "Cookie": self._session.cookie_header(token),
            } if token else {})
            if response.status == 200:
                doc = _decode_event(response.body)
                if not isinstance(doc.get("accounts"), list):
                    raise ValueError("Invalid bridge accounts envelope.")
                return [_account_row(item, self.spec) for item in doc["accounts"]]
            if attempt == 0 and response.status is not None and needs_relogin(
                _ACCOUNTS_PATH, response.status, response.body, profile=self.spec.profile,
            ):
                token = await self._session.session(force=True, stale=token)
                if token:
                    continue
            raise OSError("Bridge account status is inaccessible.")
        raise OSError("Bridge account status is inaccessible.")

    async def status(self) -> dict[str, Any]:
        """Read and normalize account metadata, retrying an expired session once; never echo upstream errors."""
        error = None
        try:
            async with asyncio.timeout(self._timeout):
                accounts = await self._get_accounts(await self._session.session())
        except TimeoutError:
            accounts, error = [], MSG.message("web_bridges.timeout")
        except (OSError, ValueError):
            accounts, error = [], MSG.message("web_bridges.unavailable")
        return {"id": self.spec.id, "label": self.spec.label, "reachable": error is None,
                "error": error, "accounts": accounts}

    def close(self) -> None:
        """Release request and login connection pools on the serving loop."""
        self._admin.close()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # Without its loop the login client's transports are already released.
        task = loop.create_task(self._auth_client.aclose())
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())


class BridgeLogin:
    """Single workspace-owned login child; the CLI owns the helper stack and its teardown lease.

    ``argv`` is None when no container CLI is configured, which disables the login action.
    """

    def __init__(self, argv: Sequence[str] | None, *, timeout_s: int,
                 clock: Callable[[], float] = time.time) -> None:
        self._argv = tuple(argv) if argv is not None else None
        self._timeout = timeout_s
        self._clock = clock
        self._status = _login_status()
        self._job: asyncio.Task[None] | None = None
        self._canceller: asyncio.Task[PanelReply] | None = None
        self._child: asyncio.subprocess.Process | None = None
        self._spawned = asyncio.Event()
        self._cleanup_pending = False
        self._closing = False

    @property
    def available(self) -> bool:
        """Whether a container CLI is configured for the login action."""
        return self._argv is not None

    def snapshot(self) -> dict[str, Any]:
        """Copy the I4 login state with the optional helper hint and whether a cleanup retry is required."""
        return {**self._status, "cleanup_pending": self._cleanup_pending}

    def _finish(self, success: bool, message: str) -> None:
        self._status = _login_status("done" if success else "failed", message=message,
                                     started_at=self._status["started_at"], finished_at=self._clock())

    async def start(self, _payload: dict[str, Any]) -> PanelReply:
        """Reserve the only job before yielding; return 202, 409 or 503 without waiting for the CLI."""
        if self._argv is None:
            return fail(503, "login_unavailable", MSG.message("web_bridges.login.unavailable"), login=self.snapshot())
        if self._closing or self._canceller is not None or (self._job is not None and not self._job.done()):
            return fail(409, "login_running", login=self.snapshot())
        if self._cleanup_pending:
            return fail(409, "cleanup_pending", login=self.snapshot())
        self._spawned.clear()
        self._status = _login_status("running", phase="starting", started_at=self._clock(),
                                     message=MSG.message("web_bridges.login.starting"))
        self._job = asyncio.create_task(self._run(self._argv), name="gemini-web-login")
        return PanelReply(202, {"login": self.snapshot()})

    async def cancel(self, _payload: dict[str, Any]) -> PanelReply:
        """Fence new starts until the recorded child and one idempotent cleanup command have settled."""
        if self._argv is None:
            return fail(503, "login_unavailable", MSG.message("web_bridges.login.unavailable"), login=self.snapshot())
        if self._canceller is None:
            self._canceller = asyncio.create_task(self._cancel(self._argv), name="gemini-web-login-cancel")
        return await asyncio.shield(self._canceller)

    @staticmethod
    def _sweep(argv: tuple[str, ...]) -> ProcessResult:
        return run_argv((*argv, "--cancel"), timeout=_SWEEP_S, env=_child_env(), max_output_bytes=_LINE_LIMIT)

    async def _cancel(self, argv: tuple[str, ...]) -> PanelReply:
        was_running = self._job is not None and not self._job.done()
        try:
            if was_running:
                self._status = _login_status("running", phase="cleanup", started_at=self._status["started_at"],
                                             message=MSG.message("web_bridges.login.cleanup"))
                await self._spawned.wait()
                if self._child is not None:
                    await self._stop_child(self._child)
                await asyncio.wait_for(asyncio.shield(self._job), timeout=_REAP_S)
            try:
                outcome = await asyncio.to_thread(self._sweep, argv)
                lines = outcome.stdout.splitlines()
                event = _decode_event(lines[-1]) if lines else {}
                clean = outcome.returncode == 0 and event.get("event") == "result" and event.get("ok") is True
                message = event.get("message")
            except (OSError, ValueError):
                clean, message = False, None
            if not clean:
                return self._cancel_failed(message)
            if was_running or self._cleanup_pending:
                self._finish(False, MSG.message("web_bridges.login.cancelled"))
            self._cleanup_pending = False
            return ok({"login": self.snapshot()})
        except TimeoutError:
            return self._cancel_failed(None)
        finally:
            self._canceller = None

    def _cancel_failed(self, message: Any) -> PanelReply:
        self._cleanup_pending = True
        self._finish(False, message[:500] if isinstance(message, str) and message else
                     MSG.message("web_bridges.login.cancel_failed"))
        return fail(503, "login_cancel_failed", login=self.snapshot())

    async def _run(self, argv: tuple[str, ...]) -> None:
        result: dict[str, Any] = {}
        code = None
        spawned = False
        fallback = "web_bridges.login.failed"
        try:
            self._child = await asyncio.create_subprocess_exec(
                *argv, "--timeout-s", str(self._timeout),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                start_new_session=True, limit=_LINE_LIMIT, env=_child_env(),
            )
            spawned = True
            self._spawned.set()
            async with asyncio.timeout(self._timeout + _STOP_GRACE_S):
                assert self._child.stdout is not None
                while line := await self._child.stdout.readline():
                    event = _decode_event(line)
                    if event.get("event") == "result":
                        result = event
                    elif event.get("event") == "phase" and self._canceller is None:
                        self._phase(event)
                code = await self._child.wait()
        except TimeoutError:
            fallback = "web_bridges.login.timeout"
        except (OSError, ValueError):
            fallback = "web_bridges.login.failed"
        finally:
            self._spawned.set()
            if self._child is not None and self._child.returncode is None:
                await self._stop_child(self._child)
            self._child = None
        if self._canceller is None:
            success = code == 0 and result.get("ok") is True and result.get("state") == "ready"
            # The CLI tears its helper down itself unless it reports otherwise or never reported at all.
            if spawned and not success and (not result or result.get("error") in _SWEEP_ERRORS):
                self._cleanup_pending = True
            message = result.get("message")
            self._finish(success, message[:500] if isinstance(message, str) and message else
                         MSG.message("web_bridges.login.done" if success else fallback))

    def _phase(self, event: dict[str, Any]) -> None:
        phase, message = event.get("phase"), event.get("message")
        if not isinstance(phase, str) or phase not in _PHASES or not isinstance(message, str):
            return
        self._status = _login_status("running", phase=phase, message=message[:500], started_at=self._status["started_at"])
        if event.get("url_hint") == "gwlogin":
            self._status["url_hint"] = "gwlogin"

    @staticmethod
    def _terminate(child: asyncio.subprocess.Process) -> None:
        try:
            child.terminate()
        except ProcessLookupError:
            return  # The recorded child exited between the check and the signal.

    async def _stop_child(self, child: asyncio.subprocess.Process) -> None:
        # SIGTERM lets the CLI run its own teardown; its dedicated process group is killed only on overrun.
        self._terminate(child)
        try:
            await asyncio.wait_for(child.wait(), _STOP_GRACE_S)
        except TimeoutError:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The recorded process group exited at the timeout boundary.
            await asyncio.wait_for(child.wait(), _REAP_S)

    def close(self) -> None:
        """Fence new jobs and request graceful teardown of the owned child only."""
        self._closing = True
        if self._child is not None and self._child.returncode is None:
            self._terminate(self._child)
        elif self._canceller is None and self._job is not None and not self._job.done():
            self._job.cancel()


class WebBridges:
    def __init__(self, bridges: Sequence[WebBridge], login: BridgeLogin) -> None:
        self.bridges = tuple(bridges)
        self.login = login

    async def status(self) -> PanelReply:
        """Return both bridge status rows with the independent login status."""
        rows = await asyncio.gather(*(bridge.status() for bridge in self.bridges))
        for row in rows:
            row["login_supported"] = row["id"] == "gw" and self.login.available
            row["login"] = self.login.snapshot() if row["login_supported"] else _login_status()
        return ok({"bridges": rows})

    def close(self) -> None:
        """Close the status clients and request login teardown during shutdown."""
        self.login.close()
        for bridge in self.bridges:
            bridge.close()
