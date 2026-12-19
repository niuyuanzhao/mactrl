"""Server-held admin sessions for workspace proxies that share the web admin protocol."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
import json
import logging

import httpx

from mpcore.credentials import CredentialBroker, SecretRef

_LOGIN_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class WebAdminProfile:
    """Describe the admin session protocol of an upstream service."""

    cookie: str
    login_path: str = "/api/auth/login"
    session_path: str = "/api/auth/session"
    default_username: str = "admin"


AISTUDIO_ADMIN = WebAdminProfile(cookie="aistudio_admin")
GEMINI_WEB_ADMIN = WebAdminProfile(cookie="gw_admin")


def is_session_set_cookie(value: str, *, profile: WebAdminProfile) -> bool:
    """Return True for an upstream Set-Cookie that issues or clears the admin session."""
    name, sep, _ = value.partition("=")
    return bool(sep) and name.strip() == profile.cookie


def needs_relogin(path: str, status: int, body: bytes, *, profile: WebAdminProfile) -> bool:
    """Return True when an upstream answer means the injected admin session has expired."""
    if status == 401:
        return b"admin_login_required" in body
    if path == profile.session_path and status == 200:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError):
            return False
        return isinstance(payload, dict) and payload.get("authenticated") is False
    return False


def parse_session_cookie(set_cookie_values: list[str], *, profile: WebAdminProfile) -> str:
    """Extract the last nonempty admin session value from upstream Set-Cookie headers."""
    token = ""
    for raw in set_cookie_values:
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            continue
        morsel = jar.get(profile.cookie)
        if morsel is not None and morsel.value:
            token = morsel.value
    return token


class WebAdminSession:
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
        profile: WebAdminProfile,
        username_ref: SecretRef | None,
        password_ref: SecretRef | None,
        client: httpx.AsyncClient,
    ) -> None:
        self.profile = profile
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
        return (username.reveal() if username is not None else self.profile.default_username), password.reveal()

    async def _login(self) -> str:
        creds = await asyncio.to_thread(self._read_credentials)
        if creds is None:
            return ""
        url = httpx.URL(self._upstream)
        origin = f"{url.scheme}://{url.netloc.decode('ascii')}"
        try:
            resp = await self._client.post(
                self._upstream + self.profile.login_path,
                json={"username": creds[0], "password": creds[1], "remember": False},
                headers={"Origin": origin},
                timeout=_LOGIN_TIMEOUT,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            _LOG.warning("%s admin login failed: %s", self.profile.cookie, type(exc).__name__)
            return ""
        token = (parse_session_cookie(resp.headers.get_list("set-cookie"), profile=self.profile)
                 if resp.is_success else "")
        if not token:
            _LOG.warning("%s admin login returned HTTP %s without a session.", self.profile.cookie, resp.status_code)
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

    def cookie_header(self, token: str) -> str:
        """Format the upstream-only Cookie header for a session value."""
        return f"{self.profile.cookie}={token}"
