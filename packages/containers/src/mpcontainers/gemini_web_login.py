"""Exclusive, disposable Camoufox login and Gemini-Web2API session handoff."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import signal
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, TextIO

import httpx
from tenacity import Retrying, retry_if_exception_type, retry_if_result, stop_after_delay, wait_fixed

from mpcore.credentials import SecretRef
from mpcore.fs import file_lock, remove_path_safe, sha256_hex, write_file_locked
from mpcore.process import ProcessResult

from .compose import _succeeded
from .datadirs import prepare_data_dirs
from .frontdoor_recover import lock_held
from .lifecycle import ContainerManager
from .prune import LOGIN_PROJECT_PREFIX, project_containers
from .specs import StackSpec

_SERVICE = "gemini-web-login"
_WEB2API = "gemini-web2api"
DEFAULT_TIMEOUT_S = 1200
_SWEEP_WAIT_S = 15
_PHASES = {
    "starting": "正在启动临时 Camoufox 登录服务。",
    "helper_ready": "临时登录服务已就绪。",
    "waiting_login": "请在临时登录页选择「添加账户 → 浏览器登录」，登录原 Gemini Web 账户并完成页面要求的验证。",
    "importing": "账户邮箱已核对；正在交接登录状态。",
    "verifying": "正在检查 Gemini Web 账户是否就绪。",
    "cleanup": "正在移除临时登录服务和本地登录数据。",
}
_ERRORS = {
    "already_running": "临时登录任务正在运行；请勿重复启动。",
    "leftover_helper": "发现上次登录的残留；请先运行 gemini-web login --cancel。",
    "cancelled": "已取消临时登录。",
    "timeout": "临时登录超时。",
    "config_error": "无法安全解析登录服务配置；请检查 AI Studio 堆栈及回环端口。",
    "docker_unavailable": "无法查询 Docker 中的临时登录服务。",
    "local_state_failed": "无法访问临时登录目录或互斥锁。",
    "helper_start_failed": "无法启动临时登录服务；请检查端口、Docker 与本地 AI Studio 镜像。",
    "helper_auth_failed": "临时登录服务未接受本次生成的管理员凭据。",
    "helper_unreachable": "无法读取临时登录服务的浏览器任务。",
    "storage_invalid": "登录状态缺少可信的账户身份，或存在多份状态；未导入。",
    "web2api_credentials": "Gemini Web 管理员凭据缺失或不可用。",
    "web2api_unreachable": "无法访问 Gemini Web 管理接口。",
    "web2api_accounts": "无法从 Gemini Web 读取账户和邮箱。",
    "email_mismatch": "登录邮箱无法唯一匹配现有 Gemini Web 账户；未导入。",
    "account_disabled": "匹配的 Gemini Web 账户已停用；未导入。",
    "helper_stop_failed": "无法在交接前停止临时浏览器；未导入。",
    "import_failed": "Gemini Web 未确认导入；请检查账户状态，不会自动重试写入。",
    "verify_failed": "Gemini Web 未确认账户已就绪；请检查账户状态。",
    "cleanup_failed": "临时登录服务或数据未能完全清理；请运行 gemini-web login --cancel。",
}
_EXIT_CODES = {"already_running": 3, "leftover_helper": 3, "timeout": 124, "cancelled": 130}


def failure_event(error: str, action: str) -> dict[str, Any]:
    """JSON line for a login command that fails before any job starts; ``status`` replies omit the event key."""
    return {**({} if action == "status" else {"event": "result"}), "ok": False, "error": error,
            "message": _ERRORS[error]}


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


def _phase(out: TextIO, phase: str, *, link: bool = False) -> None:
    hint = {"url_hint": "gwlogin"} if link else {}
    _emit(out, event="phase", phase=phase, message=_PHASES[phase], **hint)


class _Login:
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
        # The short minimum wait absorbs a concurrent read-only --status probe of the same lock.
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
        # Keep data private if container removal cannot be confirmed, so --cancel can retry safely.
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

    def _auth(self, client: httpx.Client, address: str, service: str, password: str = "") -> None:
        if service == _SERVICE:
            username, cookie, error = "admin", "aistudio_admin", "helper_auth_failed"
        else:
            cookie, error = "gw_admin", "web2api_credentials"
            try:
                directory = self.root / _WEB2API
                if directory.is_symlink():
                    raise ValueError
                path = directory / ".env"
                username = self._credential(path, "dotenv_key", key="ADMIN_USERNAME") or "admin"
                password = self._credential(path, "dotenv_key", key="ADMIN_PASSWORD", strip=False)
            except (OSError, ValueError):
                raise _Failure(error) from None
        if not password:
            raise _Failure(error)
        client.cookies.clear()
        try:
            result = self._request(client, "POST", address + "/api/auth/login", error,
                                   offline_ok=True, request_body={"username": username, "password": password})
        except httpx.CookieConflict:
            raise _Failure(error) from None
        if result is None:
            raise _Failure("helper_unreachable" if service == _SERVICE else "web2api_unreachable")
        if result.get("authenticated") is not True or cookie not in client.cookies:
            raise _Failure(error)

    def _web_accounts(self, client: httpx.Client, address: str) -> list[dict]:
        result = self._request(client, "GET", address + "/api/accounts", "web2api_accounts", offline_ok=True)
        if result is None:
            raise _Failure("web2api_unreachable")
        rows = result.get("accounts")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise _Failure("web2api_accounts")
        return rows

    def _storage(self, client: httpx.Client, address: str) -> tuple[str, str] | None:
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
            # The helper may publish an initial snapshot before its browser verification is done.
            # Only use a finalized browser task and a single contained storage-state file.
            auth = self.data / "auth"
            path, = auth.glob("*/storage-state.json")
            if self.data.is_symlink() or auth.is_symlink() or path.parent.is_symlink():
                raise ValueError
            raw = self._credential(path, "plain_file", strip=False)
            state = json.loads(raw)
            source = state["aistudio2api"]["source"]
            email = source["email"].strip().lower()
            if source["browser"] != "camoufox" or "@" not in email or not state["cookies"]:
                raise ValueError
            task, = complete
            item, = task["items"]
            if item["state"] != "done" or item["label"].strip().lower() != email:
                raise ValueError
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            raise _Failure("storage_invalid") from None
        return email, raw

    def _run(self, out: TextIO, clients: Callable[[], httpx.Client]) -> str:
        if not self.bridge.enabled:
            raise _Failure("config_error")
        helper_url = self._address(self.helper, _SERVICE)
        web_url = self._address(self.bridge, _WEB2API)
        if helper_url == web_url:
            raise _Failure("config_error")
        with clients() as web, clients() as helper:
            self._auth(web, web_url, _WEB2API)
            if not any(isinstance(row.get("email"), str) and row["email"].strip()
                       for row in self._web_accounts(web, web_url)):
                raise _Failure("web2api_accounts")

            _phase(out, "starting")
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
            self.budget._poll(lambda: self._request(helper, "GET", helper_url + "/health", "helper_start_failed",
                                                     cap=2, offline_ok=True))
            self._auth(helper, helper_url, _SERVICE, password=password)
            _phase(out, "helper_ready", link=True)
            _phase(out, "waiting_login", link=True)
            email, raw = self.budget._poll(lambda: self._storage(helper, helper_url))

            # Stop the browser before the new session is used by Web2API. Re-read the
            # account list just before writing; never match the slug or create an account.
            self._compose(["stop", "--timeout", "3", _SERVICE], "helper_stop_failed",
                          timeout=self.budget._remaining(8))
            self._auth(web, web_url, _WEB2API)
            matches = [row for row in self._web_accounts(web, web_url) if isinstance(row.get("email"), str)
                       and row["email"].strip().lower() == email]
            if len(matches) != 1:
                raise _Failure("email_mismatch")
            account_id = matches[0].get("account_id")
            if not isinstance(account_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", account_id):
                raise _Failure("web2api_accounts")
            if matches[0].get("enabled") is not True:
                raise _Failure("account_disabled")

            def change(action: str, error: str, body: dict | None = None) -> str | None:
                result = self._request(web, "POST", f"{web_url}/api/accounts/{account_id}/{action}", error,
                                       cap=60, request_body=body)
                account = result.get("account")
                if not isinstance(account, dict) or account.get("account_id") != account_id:
                    raise _Failure(error)
                return account.get("state")

            _phase(out, "importing")
            state = change("cookie", "import_failed", {"cookies": raw})
            _phase(out, "verifying")
            if state != "ready" and change("verify", "verify_failed") != "ready":
                raise _Failure("verify_failed")
            return account_id

    def _execute(self, action: str, out: TextIO, clients: Callable[[], httpx.Client]) -> dict:
        if action == "status":
            cli_active = lock_held(self.lease_path)
            present = self._present()
            running = bool(self._containers(running_only=True))
            leftover = present or bool(self._containers()) or lock_held(self.fence_path)
            return {"state": "running" if cli_active else "leftover" if leftover else "idle",
                    "cli_active": cli_active, "running": running, "data_present": present}

        with ExitStack() as lease:
            self._hold(lease, self.lease_path, 0, "already_running")
            # With the lease held, any helper resource belongs to an exited CLI.
            if action == "cancel":
                _phase(out, "cleanup")
                self._fence = self._hold(lease, self.fence_path, _SWEEP_WAIT_S, "cleanup_failed")
                self._cleanup(sweep=True)
                return {"state": "idle"}
            self._fence = self._hold(lease, self.fence_path, 0, "leftover_helper")
            if self._present() or self._containers(timeout=self.budget._remaining(5)):
                raise _Failure("leftover_helper")
            try:
                return {"account": self._run(out, clients), "state": "ready"}
            finally:
                try:
                    _phase(out, "cleanup")
                finally:
                    self._cleanup()


def run_login(manager: ContainerManager, action: str, timeout: float, out: TextIO, *,
              http_client: Callable[[], httpx.Client] | None = None) -> int:
    """Run login, sweep abandoned resources, or report scoped Docker status as JSON lines."""
    if action not in {"login", "cancel", "status"} or not 0 < timeout < math.inf:
        raise ValueError("Invalid Gemini Web login action or deadline.")
    clients = http_client or (lambda: httpx.Client(trust_env=False, follow_redirects=False))
    budget = _Budget(timeout)
    event = {} if action == "status" else {"event": "result"}
    with budget._signals():
        try:
            result = _Login(manager, budget)._execute(action, out, clients)
            if budget.cancelled:
                raise _Failure("cancelled")
        except (_Failure, OSError, KeyError, ValueError) as exc:
            code = exc.code if isinstance(exc, _Failure) else "local_state_failed"
            if budget.cancelled and code != "cleanup_failed":
                code = "cancelled"
            _emit(out, **event, ok=False, error=code, message=_ERRORS[code])
            return _EXIT_CODES.get(code, 1)
        _emit(out, **event, ok=True, **result)
        return 0
