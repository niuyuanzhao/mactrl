"""Server-held AIStudio2API admin session shared by every request of the a2a sub-port proxy."""

from __future__ import annotations

import asyncio
from http.cookies import CookieError, SimpleCookie
import json
import logging
from urllib.parse import urlsplit

import httpx

from mpcore.credentials import CredentialBroker, SecretRef
from mpworkspace.proxy.settings import A2A_DEFAULT_USERNAME

A2A_COOKIE = "aistudio_admin"
A2A_SESSION_PATH = "/api/auth/session"
_LOGIN_PATH = "/api/auth/login"
_LOGIN_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_LOG = logging.getLogger(__name__)


def is_session_set_cookie(value: str) -> bool:
    """Return True for an upstream Set-Cookie that issues or clears the admin session."""
    return A2A_COOKIE in value


def needs_relogin(path: str, status: int, body: bytes) -> bool:
    """Return True when an upstream answer means the injected admin session has expired."""
    if status == 401 and b"admin_login_required" in body:
        return True
    return path == A2A_SESSION_PATH and status == 200 and b'"authenticated":false' in body


def parse_session_cookie(set_cookie_values: list[str]) -> str:
    """Extract the last nonempty admin session value from upstream Set-Cookie headers."""
    token = ""
    for raw in set_cookie_values:
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            continue
        morsel = jar.get(A2A_COOKIE)
        if morsel is not None and morsel.value:
            token = morsel.value
    return token


class A2ASessionManager:
    """Log in once with server-held credentials and share the session across concurrent requests.

    Credentials are re-read through the broker on every login, so a rotated password applies
    without a restart. A forced refresh reuses a session another request already renewed, so
    one expiry costs exactly one login.
    """

    def __init__(
        self,
        upstream_url: str,
        broker: CredentialBroker,
        *,
        username_ref: SecretRef | None,
        password_ref: SecretRef | None,
        client: httpx.AsyncClient,
    ) -> None:
        self._upstream = upstream_url.rstrip("/")
        self._broker = broker
        self._username_ref = username_ref
        self._password_ref = password_ref
        self._client = client
        self._token = ""
        self._lock: asyncio.Lock | None = None

    def describe_credentials(self) -> str:
        """Name the configured credential references (never their values) for operator messages."""
        names = [ref.name for ref in (self._username_ref, self._password_ref) if ref is not None]
        return ", ".join(names) if names else "none configured"

    def _read_credentials(self) -> tuple[str, str] | None:
        if self._password_ref is None:
            return None
        password = self._broker.resolve(self._password_ref)
        if password is None:
            return None
        username = self._broker.resolve(self._username_ref) if self._username_ref is not None else None
        return (username.reveal() if username is not None else A2A_DEFAULT_USERNAME), password.reveal()

    async def _login(self) -> str:
        creds = await asyncio.to_thread(self._read_credentials)
        if creds is None:
            return ""
        hostport = urlsplit(self._upstream).netloc
        body = json.dumps({"username": creds[0], "password": creds[1], "remember": False}).encode("utf-8")
        try:
            resp = await self._client.post(
                self._upstream + _LOGIN_PATH,
                content=body,
                headers={"Host": hostport, "Origin": f"http://{hostport}", "Content-Type": "application/json"},
                timeout=_LOGIN_TIMEOUT,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            _LOG.warning("a2a admin login failed: %s", type(exc).__name__)
            return ""
        token = parse_session_cookie(resp.headers.get_list("set-cookie"))
        if not token:
            _LOG.warning("a2a admin login returned HTTP %s without a session cookie.", resp.status_code)
        return token

    async def session(self, *, force: bool = False, stale: str = "") -> str:
        """Return the shared session value, logging in when absent or when ``stale`` was rejected."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._token and (not force or self._token != stale):
                return self._token
            self._token = ""
            self._token = await self._login()
            return self._token
