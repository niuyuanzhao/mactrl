"""Capture a finalized browser session in an exclusive, disposable Camoufox helper."""

from __future__ import annotations

import json
import math
import os
import secrets
import signal
import stat
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import httpx
from tenacity import Retrying, retry_if_exception_type, retry_if_result, stop_after_delay, wait_fixed

from mpcore.credentials import SecretRef
from mpcore.fs import file_lock, remove_path_safe, sha256_hex, write_file_locked
from mpcore.process import ProcessResult
from mpcore.scoped_fs import open_scoped_directory, open_scoped_root, stage_and_publish_pinned

from .compose import _succeeded
from .datadirs import prepare_data_dirs
from .frontdoor_recover import lock_held
from .lifecycle import ContainerManager
from .prune import LOGIN_PROJECT_PREFIX, project_containers
from .specs import StackSpec

_SERVICE = "gemini-web-login"
DEFAULT_TIMEOUT_S = 1200
_SWEEP_WAIT_S = 15
_PHASES = {
    "starting": "正在启动临时 Camoufox 登录服务。",
    "helper_ready": "临时登录服务已就绪。",
    "waiting_login": "请在临时登录页选择「添加账户 → 浏览器登录」，登录账户并完成页面要求的验证。",
    "exporting": "浏览器已停止；正在保存登录状态。",
    "cleanup": "正在移除临时登录服务和本地登录数据。",
}
_ERRORS = {
    "already_running": "临时登录任务正在运行；请勿重复启动。",
    "leftover_helper": "发现上次登录的残留；请先运行 browser-login cancel。",
    "cancelled": "已取消临时登录。",
    "timeout": "临时登录超时。",
    "config_error": "无法安全解析登录服务配置；请检查 AI Studio 堆栈及回环端口。",
    "docker_unavailable": "无法查询 Docker 中的临时登录服务。",
    "local_state_failed": "无法访问临时登录目录或互斥锁。",
    "helper_start_failed": "无法启动临时登录服务；请检查端口、Docker 与本地 AI Studio 镜像。",
    "helper_auth_failed": "临时登录服务未接受本次生成的管理员凭据。",
    "helper_unreachable": "无法读取临时登录服务的浏览器任务。",
    "storage_invalid": "登录状态缺少可信的账户身份，或存在多份状态；未交接。",
    "helper_stop_failed": "无法在交接前停止临时浏览器；未交接。",
    "cleanup_failed": "临时登录服务或数据未能完全清理；请运行 browser-login cancel。",
    "invalid_output": "输出路径无效；请选择临时服务目录之外的普通文件。",
    "export_failed": "无法安全保存登录状态；请检查输出路径。",
}
_EXIT_CODES = {"invalid_output": 2, "already_running": 3, "leftover_helper": 3, "timeout": 124, "cancelled": 130}

_Result = dict[str, Any]
_Clients = Callable[[], httpx.Client]
_Phase = Callable[..., None]


@dataclass(frozen=True)
class CapturedBrowserSession:
    """A finalized Camoufox state; raw credentials are excluded from its repr."""

    email: str
    raw_state: bytes = field(repr=False)
    cookie_count: int


_Sink = Callable[[CapturedBrowserSession], _Result]


class _Failure(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Budget:
    def __init__(self, timeout: float) -> None:
        self.deadline = time.monotonic() + timeout
        self.cancelled = False
        self._can_interrupt = False

    def _signal(self, _number: int, _frame: object) -> None:
        self.cancelled = True
        if self._can_interrupt:
            raise _Failure("cancelled")

    @contextmanager
    def _signals(self) -> Iterator[None]:
        with ExitStack() as restore:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(sig, self._signal)
                restore.callback(signal.signal, sig, previous)
            yield

    def _remaining(self, cap: float = math.inf) -> float:
        if self.cancelled:
            raise _Failure("cancelled")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _Failure("timeout")
        return min(cap, remaining)

    @contextmanager
    def _interruptible(self) -> Iterator[None]:
        # Never interrupt a subprocess launch or teardown mid-operation.
        try:
            self._can_interrupt = True
            self._remaining()
            yield
        finally:
            self._can_interrupt = False

    def _pause(self, seconds: float) -> None:
        with self._interruptible():
            time.sleep(self._remaining(seconds))

    def _poll(self, sample: Callable[[], Any]) -> Any:
        def probe() -> Any:
            self._remaining()
            return sample()

        return Retrying(wait=lambda _: 1, retry=retry_if_result(lambda result: result is None), sleep=self._pause)(probe)


def _emit(out: TextIO, **event: Any) -> None:
    print(json.dumps(event, ensure_ascii=False), file=out, flush=True)


def failure_event(error: str, action: str, *, errors: Mapping[str, str] = _ERRORS) -> dict[str, Any]:
    """Build a redacted failure result; status has no event key."""
    return {**({} if action == "status" else {"event": "result"}), "ok": False, "error": error,
            "message": errors[error]}


class _Camoufox:
    def __init__(self, manager: ContainerManager, budget: _Budget) -> None:
        self.manager = manager
        self.budget = budget
        self.bridge = manager.resolved.stack("aistudio2api")
        self.root = manager.resolved.data_root.resolve()
        self.data = self.root / _SERVICE
        project = LOGIN_PROJECT_PREFIX + sha256_hex(os.fsencode(self.root))[:20]
        self.helper = self.bridge.model_copy(update={
            "name": _SERVICE, "project_name": project,
            "env": {**self.bridge.env, "PLATFORM_DATA_ROOT": str(self.root)},
        })
        self._attempted_start = False
        locks = self.root / ".locks"
        self.lease_path = locks / (_SERVICE + ".lock")
        # Mutating Compose children inherit this lock, so a sweep cannot race an orphaned child.
        self.fence_path = locks / (_SERVICE + ".compose.lock")
        self._fence: int | None = None

    def _hold(self, lease: ExitStack, path: Path, wait: float, error: str) -> int:
        # The short minimum wait absorbs a concurrent read-only status probe of the same lock.
        retry = Retrying(stop=stop_after_delay(max(wait, .5)), wait=wait_fixed(.1), sleep=self.budget._pause,
                         retry=retry_if_exception_type(BlockingIOError), reraise=True)
        try:
            return retry(lambda: lease.enter_context(file_lock(path, blocking=False)))
        except BlockingIOError:
            raise _Failure(error) from None

    def _containers(self, *, running_only: bool = False, timeout: float = 5) -> list[str]:
        def docker(argv: Sequence[str], cap: float) -> ProcessResult:
            return self.manager._runner(self.helper, min(cap, timeout), client=False)(argv)

        try:
            return project_containers(docker, self.manager.context, self.helper.project_name, running_only=running_only)
        except (RuntimeError, OSError):
            raise _Failure("docker_unavailable") from None

    def _present(self) -> bool:
        try:
            self.data.lstat()
            return True
        except FileNotFoundError:
            return False

    def _address(self, stack: StackSpec, service: str) -> str:
        try:
            model = self.manager.model(stack, services=(service,), timeout=self.budget._remaining(5))
            spec = model["services"][service]
            data = [v for v in spec["volumes"] if v["target"] == "/data"]
            if (len(data) != 1 or data[0]["type"] != "bind"
                    or Path(data[0]["source"]).resolve() != self.root / service):
                raise ValueError
            port, = spec["ports"]
            published = int(port["published"])
            if port["host_ip"] != "127.0.0.1" or port["protocol"] != "tcp" or not 0 < published < 65536:
                raise ValueError
        except (RuntimeError, OSError, KeyError, ValueError, TypeError):
            raise _Failure("config_error") from None
        return f"http://127.0.0.1:{published}"

    def _compose(self, argv: list[str], error: str, *, timeout: float = 10, release: bool = False) -> None:
        if self._fence is None:
            raise _Failure(error)
        try:
            runner = self.manager._compose(self.helper, timeout, client=False, pass_fds=(self._fence,))
            result = runner.run_selected([self.helper], argv, release_lock_after_down=release)[_SERVICE]
        except (RuntimeError, OSError, KeyError):
            raise _Failure(error) from None
        if not _succeeded(result):
            raise _Failure(error)

    def _cleanup(self, *, sweep: bool = False) -> None:
        # Keep data private if container removal cannot be confirmed, so cancel can retry safely.
        if self._attempted_start or sweep:
            self._compose(["down", "--timeout", "3", _SERVICE], "cleanup_failed", release=True)
        try:
            remove_path_safe(self.data)
        except OSError:
            raise _Failure("cleanup_failed") from None

    def _credential(self, path: Path, source: str, *, key: str | None = None, strip: bool = True) -> str:
        ref = SecretRef(name=key or "login storage state", source=source, location=str(path),
                        key=key, strip=strip, require_mode_0600=True)
        secret = self.manager.ports.broker.resolve(ref)
        return secret.reveal() if secret is not None else ""

    def _request(self, client: httpx.Client, method: str, url: str, error: str, *, cap: float = 5,
                 offline_ok: bool = False, request_body: dict | None = None) -> dict | None:
        try:
            with self.budget._interruptible():
                response = client.request(method, url, timeout=self.budget._remaining(cap), json=request_body)
            if not response.is_success:
                raise _Failure(error)
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
            return result
        except httpx.TransportError:
            if offline_ok:
                return None
            raise _Failure(error) from None
        except (httpx.HTTPError, ValueError):
            raise _Failure(error) from None

    def _auth(self, client: httpx.Client, address: str, *, username: str, password: str,
              cookie: str, error: str, unreachable: str) -> None:
        if not password:
            raise _Failure(error)
        client.cookies.clear()
        try:
            result = self._request(client, "POST", address + "/api/auth/login", error,
                                   offline_ok=True, request_body={"username": username, "password": password})
        except httpx.CookieConflict:
            raise _Failure(error) from None
        if result is None:
            raise _Failure(unreachable)
        if result.get("authenticated") is not True or cookie not in client.cookies:
            raise _Failure(error)

    def _storage(self, client: httpx.Client, address: str) -> CapturedBrowserSession | None:
        tasks = self._request(client, "GET", address + "/api/accounts/tasks", "helper_unreachable").get("tasks")
        if not isinstance(tasks, list) or not all(isinstance(task, dict) for task in tasks):
            raise _Failure("helper_unreachable")
        browser_tasks = [task for task in tasks if task.get("kind") == "login" and task.get("view")]
        if any(task.get("state") == "running" for task in browser_tasks):
            return None
        complete = [task for task in browser_tasks if task.get("state") == "done"]
        if not complete:
            return None
        try:
            # Ignore snapshots published before browser verification is done.
            auth = self.data / "auth"
            path, = auth.glob("*/storage-state.json")
            if self.data.is_symlink() or auth.is_symlink() or path.parent.is_symlink():
                raise ValueError
            raw = self._credential(path, "plain_file", strip=False)
            state = json.loads(raw)
            source = state["aistudio2api"]["source"]
            email = source["email"].strip().lower()
            cookies = state["cookies"]
            if source["browser"] != "camoufox" or "@" not in email or not isinstance(cookies, list) or not cookies:
                raise ValueError
            task, = complete
            item, = task["items"]
            if item["state"] != "done" or item["label"].strip().lower() != email:
                raise ValueError
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            raise _Failure("storage_invalid") from None
        return CapturedBrowserSession(email, raw.encode("utf-8"), len(cookies))

    def _capture(self, address: str, client: httpx.Client, phase: _Phase) -> CapturedBrowserSession:
        phase("starting")
        password = secrets.token_hex(32)
        prepare_data_dirs(self.root, (_SERVICE,))
        write_file_locked(self.data / ".env", (
            "AISTUDIO_AUTH_STATES=auth\nLISTEN_ADDR=0.0.0.0:2048\nAUTO_START=false\n"
            "REQUEST_BODY_LOG=false\nLOG_FILE=false\nADMIN_AUTH_ENABLED=true\nADMIN_USERNAME=admin\n"
            f"ADMIN_PASSWORD={password}\nPROXY_API_KEY={secrets.token_hex(32)}\n"
        ).encode(), mode="create_exclusive", file_mode=0o600, already_locked=True)
        self._attempted_start = True
        self._compose(["up", "-d", "--no-deps", "--no-build", "--pull", "never", _SERVICE],
                      "helper_start_failed", timeout=self.budget._remaining(15))
        self.budget._poll(lambda: self._request(client, "GET", address + "/health", "helper_start_failed",
                                                 cap=2, offline_ok=True))
        self._auth(client, address, username="admin", password=password, cookie="aistudio_admin",
                   error="helper_auth_failed", unreachable="helper_unreachable")
        phase("helper_ready", link=True)
        phase("waiting_login", link=True)
        captured = self.budget._poll(lambda: self._storage(client, address))
        self._compose(["stop", "--timeout", "3", _SERVICE], "helper_stop_failed", timeout=self.budget._remaining(8))
        self.budget._remaining()
        return captured

    def _execute(self, action: str, clients: _Clients, phase: _Phase, prepare: _Prepare) -> _Result:
        if action == "status":
            cli_active = lock_held(self.lease_path)
            present = self._present()
            running = bool(self._containers(running_only=True))
            leftover = present or bool(self._containers()) or lock_held(self.fence_path)
            return {"state": "running" if cli_active else "leftover" if leftover else "idle",
                    "cli_active": cli_active, "running": running, "data_present": present}

        with ExitStack() as lease:
            self._hold(lease, self.lease_path, 0, "already_running")
            # With the lease held, any preexisting helper resource belongs to an exited CLI.
            if action == "cancel":
                phase("cleanup")
                self._fence = self._hold(lease, self.fence_path, _SWEEP_WAIT_S, "cleanup_failed")
                self._cleanup(sweep=True)
                return {"state": "idle"}
            self._fence = self._hold(lease, self.fence_path, 0, "leftover_helper")
            if self._present() or self._containers(timeout=self.budget._remaining(5)):
                raise _Failure("leftover_helper")
            try:
                if not self.bridge.enabled:
                    raise _Failure("config_error")
                address = self._address(self.helper, _SERVICE)
                with ExitStack() as opened:
                    sink = prepare(self, address, opened, clients, phase)
                    helper = opened.enter_context(clients())
                    return sink(self._capture(address, helper, phase))
            finally:
                try:
                    phase("cleanup")
                finally:
                    self._cleanup()


_Prepare = Callable[[_Camoufox, str, ExitStack, _Clients, _Phase], _Sink]


def _run_capture(manager: ContainerManager, action: str, timeout: float, out: TextIO, *,
                 prepare: _Prepare, http_client: _Clients | None,
                 phases: Mapping[str, str] = _PHASES, errors: Mapping[str, str] = _ERRORS) -> int:
    def phase(name: str, *, link: bool = False) -> None:
        hint = {"url_hint": "gwlogin"} if link else {}
        _emit(out, event="phase", phase=name, message=phases[name], **hint)

    clients = http_client or (lambda: httpx.Client(trust_env=False, follow_redirects=False))
    budget = _Budget(timeout)
    with budget._signals():
        try:
            result = _Camoufox(manager, budget)._execute(action, clients, phase, prepare)
            if budget.cancelled:
                raise _Failure("cancelled")
        except (_Failure, OSError, KeyError, ValueError) as exc:
            code = exc.code if isinstance(exc, _Failure) else "local_state_failed"
            if budget.cancelled and code != "cleanup_failed":
                code = "cancelled"
            _emit(out, **failure_event(code, action, errors=errors))
            return _EXIT_CODES.get(code, 1)
        event = {} if action == "status" else {"event": "result"}
        _emit(out, **event, ok=True, **result)
        return 0


@dataclass(frozen=True)
class _Output:
    path: Path
    fd: int

    def _export(self, session: CapturedBrowserSession) -> _Result:
        try:
            current = open_scoped_root(self.path.parent)
            try:
                if not os.path.samestat(os.fstat(self.fd), os.fstat(current)):
                    raise ValueError("Output parent changed during capture.")
            finally:
                os.close(current)
            stage_and_publish_pinned(self.fd, self.path.name, session.raw_state, file_mode=0o600)
        except (OSError, ValueError):
            raise _Failure("export_failed") from None
        return {"email": session.email, "cookie_count": session.cookie_count,
                "output": str(self.path), "state": "captured"}


def _output_parent(manager: ContainerManager, output: str | Path, opened: ExitStack) -> _Output:
    path = Path(output).expanduser().absolute()
    if not path.name or os.path.basename(output) in ("", ".", "..") or ".." in path.parts or "\0" in os.fspath(path):
        raise ValueError("Expected a file path without parent traversal.")
    # macOS exposes these two root-owned system directories through fixed aliases.
    if sys.platform == "darwin" and path.parts[1] in ("tmp", "var"):
        alias = Path(path.anchor, path.parts[1])
        if alias.is_symlink() and alias.lstat().st_uid == 0 and os.readlink(alias) == f"private/{alias.name}":
            path = Path("/private", *path.parts[1:])
    root = manager.resolved.data_root.resolve()
    # Include names that alias the reserved tree on case-insensitive macOS volumes.
    def folded(item: Path) -> Path:
        return Path(unicodedata.normalize("NFD", os.fspath(item)).casefold())

    if any(folded(path).is_relative_to(folded(root / name)) for name in (_SERVICE, ".locks")):
        raise ValueError("Output is inside the disposable helper or its locks.")
    parent = path.parent
    anchor = open_scoped_root(parent.anchor)
    try:
        fd = open_scoped_directory(parent.parts[1:], dir_fd=anchor, create=True)
    finally:
        os.close(anchor)
    opened.callback(os.close, fd)
    with suppress(FileNotFoundError):
        if not stat.S_ISREG(os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode):
            raise ValueError("Output target must be a regular file.")
    return _Output(path, fd)


def run_browser_login(manager: ContainerManager, action: str, timeout: float, out: TextIO, *,
                      output: Path | str | None = None, http_client: Callable[[], httpx.Client] | None = None) -> int:
    """Capture a private storage-state file, report scoped status, or sweep an abandoned helper."""
    if action not in {"capture", "status", "cancel"} or not 0 < timeout < math.inf:
        raise ValueError("Invalid browser login action or deadline.")
    if (output is not None) != (action == "capture"):
        raise ValueError("An output path is required only for capture.")

    with ExitStack() as opened:
        try:
            target = _output_parent(manager, output, opened) if output is not None else None
        except (OSError, RuntimeError, ValueError):
            _emit(out, **failure_event("invalid_output", action))
            return _EXIT_CODES["invalid_output"]

        def prepare(capture: _Camoufox, _address: str, _opened: ExitStack,
                    _clients: _Clients, phase: _Phase) -> _Sink:
            if target is None:
                raise _Failure("invalid_output")

            def export(session: CapturedBrowserSession) -> _Result:
                phase("exporting")
                capture.budget._remaining()
                return target._export(session)

            return export

        return _run_capture(manager, action, timeout, out, prepare=prepare, http_client=http_client)
