"""Renew a Gemini-Web2API account using a disposable Camoufox session."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any, TextIO

import httpx

from . import browser_login
from .browser_login import (
    DEFAULT_TIMEOUT_S as DEFAULT_TIMEOUT_S, CapturedBrowserSession, _Camoufox, _Clients, _Failure,
    _Phase, _Result, _Sink,
)
from .lifecycle import ContainerManager

_WEB2API = "gemini-web2api"
_PHASES = {
    **browser_login._PHASES,
    "waiting_login": "请在临时登录页选择「添加账户 → 浏览器登录」，登录原 Gemini Web 账户并完成页面要求的验证。",
    "importing": "账户邮箱已核对；正在交接登录状态。",
    "verifying": "正在检查 Gemini Web 账户是否就绪。",
}
_ERRORS = {
    **browser_login._ERRORS,
    "leftover_helper": "发现上次登录的残留；请先运行 gemini-web login --cancel。",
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


def failure_event(error: str, action: str) -> dict[str, Any]:
    """JSON line for a login command that fails before any job starts; status omits the event key."""
    return browser_login.failure_event(error, action, errors=_ERRORS)


def _auth(capture: _Camoufox, client: httpx.Client, address: str) -> None:
    error = "web2api_credentials"
    try:
        directory = capture.root / _WEB2API
        if directory.is_symlink():
            raise ValueError
        path = directory / ".env"
        username = capture._credential(path, "dotenv_key", key="ADMIN_USERNAME") or "admin"
        password = capture._credential(path, "dotenv_key", key="ADMIN_PASSWORD", strip=False)
    except (OSError, ValueError):
        raise _Failure(error) from None
    capture._auth(client, address, username=username, password=password, cookie="gw_admin",
                  error=error, unreachable="web2api_unreachable")


def _accounts(capture: _Camoufox, client: httpx.Client, address: str) -> list[dict]:
    result = capture._request(client, "GET", address + "/api/accounts", "web2api_accounts", offline_ok=True)
    if result is None:
        raise _Failure("web2api_unreachable")
    rows = result.get("accounts")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise _Failure("web2api_accounts")
    return rows


def _prepare(capture: _Camoufox, helper_address: str, opened: ExitStack, clients: _Clients, phase: _Phase) -> _Sink:
    address = capture._address(capture.bridge, _WEB2API)
    if helper_address == address:
        raise _Failure("config_error")
    client = opened.enter_context(clients())
    _auth(capture, client, address)
    if not any(isinstance(row.get("email"), str) and row["email"].strip()
               for row in _accounts(capture, client, address)):
        raise _Failure("web2api_accounts")

    def deliver(session: CapturedBrowserSession) -> _Result:
        # Re-read just before writing; never match the slug or create an account.
        _auth(capture, client, address)
        matches = [row for row in _accounts(capture, client, address) if isinstance(row.get("email"), str)
                   and row["email"].strip().lower() == session.email]
        if len(matches) != 1:
            raise _Failure("email_mismatch")
        account_id = matches[0].get("account_id")
        if not isinstance(account_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", account_id):
            raise _Failure("web2api_accounts")
        if matches[0].get("enabled") is not True:
            raise _Failure("account_disabled")

        def change(action: str, error: str, body: dict | None = None) -> str | None:
            result = capture._request(client, "POST", f"{address}/api/accounts/{account_id}/{action}", error,
                                      cap=60, request_body=body)
            account = result.get("account")
            if not isinstance(account, dict) or account.get("account_id") != account_id:
                raise _Failure(error)
            return account.get("state")

        phase("importing")
        state = change("cookie", "import_failed", {"cookies": session.raw_state.decode("utf-8")})
        phase("verifying")
        if state != "ready" and change("verify", "verify_failed") != "ready":
            raise _Failure("verify_failed")
        return {"account": account_id, "state": "ready"}

    return deliver


def run_login(manager: ContainerManager, action: str, timeout: float, out: TextIO, *,
              http_client: Callable[[], httpx.Client] | None = None) -> int:
    """Run login, sweep abandoned resources, or report scoped Docker status as JSON lines."""
    if action not in {"login", "cancel", "status"} or not 0 < timeout < math.inf:
        raise ValueError("Invalid Gemini Web login action or deadline.")
    return browser_login._run_capture(manager, action, timeout, out, prepare=_prepare,
                                      http_client=http_client, phases=_PHASES, errors=_ERRORS)
