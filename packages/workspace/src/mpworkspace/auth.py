"""Workspace identity: password records, signed sessions, loopback and Tailscale-serve entrances.

Identity resolution order (one implementation shared by HTTP, WebSocket and proxy surfaces):

1. Tailscale-serve entrance: a listener bound to loopback only and marked
   ``serve_entrance``. A request arriving there must carry ``Tailscale-User-Login``
   (transport sanity check; missing stamp is refused outright and never falls
   through to the loopback bypass) AND must present a valid signed session cookie
   from ``/login``. ``Tailscale-User-Login`` alone never bypasses password login.
2. Loopback bypass: a TCP peer on loopback is the local user, unless the server
   runs with ``require_password``.
3. Signed session cookie (long-lived 365-day remembered login until manual logout).
4. HTTP Basic credentials (checked by the request handler off the event loop,
   not accepted on the serve entrance).

A browser that pressed sign-out clears its session cookie (requiring password
login again on remote/serve entrances) and carries an unsigned marker cookie
that suppresses the local loopback bypass for that browser.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import os
from pathlib import Path
from html import escape

from tornado.web import create_signed_value, decode_signed_value

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.fs import write_file_locked
from mpcore.http_guard import check_safe_next_url
from mpworkspace.config import WorkspaceConfig, hash_password
from mpworkspace.ui_text import ui_text

LOCAL_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
SESSION_COOKIE = "workspace_user"
SIGNOUT_COOKIE = "workspace_signedout"
SERVE_LOGIN_HEADER = "Tailscale-User-Login"
_SESSION_VALUE = b"ok"
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1
_SCRYPT_MAXMEM = 64 * 1024**2
_MIN_COOKIE_SECRET = 32
_MAX_SERVE_LOGIN = 200
_MAX_PASSWORD_BYTES = 1024
_WORKSPACE_COOKIE_NAMES = frozenset({SESSION_COOKIE.lower(), SIGNOUT_COOKIE.lower()})


def strip_workspace_cookies(cookie_header: str) -> str:
    """Drop workspace-owned session/signout cookies from a forwarded Cookie header."""
    if not cookie_header:
        return ""
    kept: list[str] = []
    for part in cookie_header.split(";"):
        piece = part.strip()
        if not piece:
            continue
        name, sep, _ = piece.partition("=")
        if sep and name.strip().lower() in _WORKSPACE_COOKIE_NAMES:
            continue
        kept.append(piece)
    return "; ".join(kept)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def encode_password_record(password: str) -> str:
    """Return a self-describing scrypt record ``scrypt:N:r:p:salt:digest`` for a password."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a nonempty string.")
    salt, digest = hash_password(password)
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def _parse_scrypt(record: str) -> tuple[int, int, int, bytes, bytes]:
    parts = record.split(":")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("Malformed scrypt password record.")
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        digest = base64.b64decode(parts[5], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Malformed scrypt password record.") from None
    if n < 2**14 or n & (n - 1) or not 1 <= r <= 32 or not 1 <= p <= 16 or len(salt) < 16 or len(digest) < 32:
        raise ValueError("Scrypt password record parameters are out of range.")
    return n, r, p, salt, digest


def validate_password_record(record: str) -> str:
    """Return a stripped supported record (``scrypt:`` or legacy ``argon2:``) or raise ValueError."""
    if not isinstance(record, str):
        raise ValueError("Password record must be text.")
    clean = record.strip()
    if clean.startswith("scrypt:"):
        _parse_scrypt(clean)
        return clean
    if clean.startswith("argon2:$argon2"):
        try:
            import argon2  # noqa: F401
        except ImportError:
            raise ValueError("Password record uses argon2 but argon2-cffi is not installed.") from None
        return clean
    raise ValueError("Unsupported password record format; run the passwd command to reset it.")


def verify_password_record(record: str, password: str) -> bool:
    """Verify a password against a scrypt or legacy argon2 record in constant time."""
    if not isinstance(password, str) or not password:
        return False
    encoded = password.encode("utf-8", "surrogatepass")
    if len(encoded) > _MAX_PASSWORD_BYTES:
        return False
    if record.startswith("scrypt:"):
        n, r, p, salt, digest = _parse_scrypt(record)
        candidate = hashlib.scrypt(encoded, salt=salt, n=n, r=r, p=p, maxmem=_SCRYPT_MAXMEM,
                                   dklen=len(digest))
        return hmac.compare_digest(candidate, digest)
    if record.startswith("argon2:"):
        from argon2 import PasswordHasher
        from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

        try:
            return PasswordHasher().verify(record[len("argon2:"):], password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False
    return False


def read_password_file(path: Path) -> str:
    """Read and validate a password record file (tightening legacy non-world-writable modes to 0600)."""
    secret = CredentialBroker().resolve(SecretRef(
        name="workspace-password", source="plain_file", location=str(path),
        require_mode_0600=True, tighten_mode_0600=True,
    ))
    if secret is None:
        raise FileNotFoundError(f"Password file missing or empty: {path}")
    return validate_password_record(secret.reveal())


def write_password_file(path: Path, record: str) -> None:
    """Atomically write a validated password record with mode 0600."""
    clean = validate_password_record(record)
    write_file_locked(Path(path), (clean + "\n").encode("ascii"), mode="atomic", file_mode=0o600)


def load_or_create_cookie_secret(path: Path) -> str:
    """Return the persisted cookie signing secret, creating a random 0600 secret once when absent."""
    target = Path(path)
    ref = SecretRef(
        name="workspace-cookie-secret", source="plain_file", location=str(target),
        require_mode_0600=True, tighten_mode_0600=True,
    )
    for _ in range(3):
        existing = CredentialBroker().resolve(ref)
        if existing is not None and len(existing.reveal()) >= _MIN_COOKIE_SECRET:
            return existing.reveal()
        fresh = _b64(os.urandom(48))
        try:
            if existing is None and not target.exists():
                write_file_locked(target, fresh.encode("ascii"), mode="create_exclusive", file_mode=0o600)
            else:
                write_file_locked(target, fresh.encode("ascii"), mode="atomic", file_mode=0o600)
        except FileExistsError:
            continue
        return fresh
    raise RuntimeError(f"Could not establish a cookie secret at {target}.")


class SessionAuth:
    """Resolve request identity and issue long-lived signed session cookies."""

    cookie_name = SESSION_COOKIE
    signout_cookie_name = SIGNOUT_COOKIE
    max_age_days = 365

    def __init__(self, config: WorkspaceConfig) -> None:
        self._salt = config.password_salt
        self._hash = config.password_hash
        self._record = config.password_record
        self._secret = SecretValue(config.cookie_secret)
        self._loopback_bypass = not config.require_password
        self._failure_lock: asyncio.Lock | None = None
        self._verify_lock: asyncio.Lock | None = None

    @property
    def has_password(self) -> bool:
        """Report whether any password verifier is configured."""
        return self._record is not None or (self._salt is not None and self._hash is not None)

    def verify_password(self, password: str) -> bool:
        """Verify a password; blocking (scrypt/argon2), so call it off the event loop."""
        if not isinstance(password, str) or not password or len(password.encode("utf-8", "surrogatepass")) > _MAX_PASSWORD_BYTES:
            return False
        if self._record is not None:
            return verify_password_record(self._record, password)
        if self._salt is None or self._hash is None:
            return False
        _, candidate = hash_password(password, self._salt)
        return hmac.compare_digest(candidate, self._hash)

    async def verify_password_paced(self, password: str) -> bool:
        """Serialize password checks off the shared pool and enforce a 1s failure delay inside the lock."""
        if self._verify_lock is None:
            self._verify_lock = asyncio.Lock()
        async with self._verify_lock:
            if isinstance(password, str) and password and len(password.encode("utf-8", "surrogatepass")) <= _MAX_PASSWORD_BYTES:
                if await asyncio.to_thread(self.verify_password, password):
                    return True
            await asyncio.sleep(1.0)
            return False

    async def delay_failure(self) -> None:
        """Serialize failed password attempts at one per second without blocking the event loop."""
        if self._failure_lock is None:
            self._failure_lock = asyncio.Lock()
        async with self._failure_lock:
            await asyncio.sleep(1.0)

    def issue_cookie_value(self) -> str:
        """Return a signed session cookie value (tornado v2 signature, value ``ok``)."""
        return create_signed_value(self._secret.reveal(), self.cookie_name, _SESSION_VALUE, version=2).decode("ascii")

    def verify_cookie_value(self, value: str | None) -> bool:
        """Verify a signed session cookie value within the configured max_age_days window."""
        if not value:
            return False
        payload = decode_signed_value(
            self._secret.reveal(), self.cookie_name, value, max_age_days=self.max_age_days, min_version=2,
        )
        return payload == _SESSION_VALUE

    def set_session_cookie(self, handler) -> None:
        """Issue the remembered session cookie and drop the sign-out marker on a handler response."""
        handler.set_cookie(
            self.cookie_name, self.issue_cookie_value(), httponly=True, samesite="Lax",
            secure=handler.request.protocol == "https" or bool(handler.settings.get("serve_entrance")),
            expires_days=self.max_age_days,
        )
        if handler.get_cookie(self.signout_cookie_name):
            handler.clear_cookie(self.signout_cookie_name)

    def sign_out(self, handler) -> None:
        """Clear the remembered session cookie and mark this browser signed out for loopback bypass."""
        handler.clear_cookie(self.cookie_name)
        handler.set_cookie(self.signout_cookie_name, "1", samesite="Lax")

    @staticmethod
    def signed_out(handler) -> bool:
        """Report whether this browser pressed sign-out (UI state, not a security boundary)."""
        return bool(handler.get_cookie(SIGNOUT_COOKIE))

    @staticmethod
    def serve_identity(handler) -> bytes | None:
        """None: not the serve entrance; b'': serve entrance without a stamp (refuse); else the login."""
        if not handler.settings.get("serve_entrance"):
            return None
        if handler.request.remote_ip not in LOCAL_IPS:
            return None
        login = handler.request.headers.get(SERVE_LOGIN_HEADER)
        if not login:
            return b""
        return login.encode("utf-8", "replace")[:_MAX_SERVE_LOGIN]

    def local_bypass(self, handler) -> bytes | None:
        """Return b'local' for a loopback TCP peer when the bypass is enabled, else None."""
        if not self._loopback_bypass:
            return None
        return b"local" if handler.request.remote_ip in LOCAL_IPS else None

    def identify(self, handler) -> bytes | None:
        """Resolve serve entrance (stamp + signed cookie), loopback bypass, then signed cookie."""
        out = self.signed_out(handler)
        who = self.serve_identity(handler)
        if who is not None:
            if not who:
                return None
            return _SESSION_VALUE if self.verify_cookie_value(handler.get_cookie(self.cookie_name)) else None
        who = self.local_bypass(handler)
        if who is not None:
            return None if out else who
        return _SESSION_VALUE if self.verify_cookie_value(handler.get_cookie(self.cookie_name)) else None

    def authenticate(self, handler) -> bytes | None:
        """Synchronous identity without Basic credentials (used by WebSocket and proxy surfaces)."""
        return self.identify(handler)

    def accepts_basic(self, handler) -> bool:
        """Report whether HTTP Basic auth is accepted on this entrance (False on serve_entrance or signed_out)."""
        return not (self.signed_out(handler) or self.serve_identity(handler) is not None)

    def basic_password(self, handler) -> str | None:
        """Extract the Basic password unless refused (serve entrance, sign-out marker) or absent."""
        if not self.accepts_basic(handler):
            return None
        header = handler.request.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return None
        try:
            raw = base64.b64decode(header[6:], validate=True).decode("utf-8", "replace")
        except (ValueError, binascii.Error):
            return None
        _, _, password = raw.partition(":")
        return password or None


_LOGIN_STYLE = """:root{color-scheme:light dark;--bg:#f5f5f7;--card:#fff;--fg:#1d1d1f;--mut:#6e6e73;
      --line:#d2d2d7;--acc:#0071e3;--err:#c1121f;
      --ctl-h:44px;--ctl-r:10px;--box-r:8px}
@media (prefers-color-scheme:dark){:root{--bg:#000;--card:#1c1c1e;--fg:#f5f5f7;
      --mut:#8e8e93;--line:#38383a;--acc:#0a84ff;--err:#ff6b6b}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
     padding:24px;background:var(--bg);color:var(--fg);
     font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
form{width:100%;max-width:320px;background:var(--card);border:1px solid var(--line);
     border-radius:var(--box-r);padding:26px 22px}
h1{margin:0 0 20px;font-size:19px;font-weight:600;text-align:center}
label{display:block;margin:0 0 6px;font-size:13px;color:var(--mut)}
input{width:100%;height:var(--ctl-h);margin:0 0 15px;padding:0 12px;font-size:16px;color:var(--fg);
      background:var(--bg);border:1px solid var(--line);border-radius:var(--ctl-r)}
input:focus{outline:2px solid var(--acc);outline-offset:-1px;border-color:var(--acc)}
button{width:100%;height:var(--ctl-h);padding:0 11px;font-size:15px;font-weight:500;color:#fff;
       background:var(--acc);border:0;border-radius:var(--ctl-r);cursor:pointer}
p.err{margin:0 0 15px;padding:9px 12px;font-size:13px;color:var(--err);
      border:1px solid var(--err);border-radius:var(--box-r)}"""


def render_login_html(next_url: str, *, error: str | None = None) -> str:
    """Render the legacy self-contained password form (stable ids, autocomplete contract, safe next)."""
    target = escape(check_safe_next_url(next_url), quote=True)
    message = f'<p class="err">{escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>{ui_text("auth.login.title")}</title>
<style>
{_LOGIN_STYLE}
</style></head><body>
<form method="post" action="/login">
<h1>{ui_text("auth.login.heading")}</h1>
{message}<input type="hidden" name="next" value="{target}">
<label for="username">{ui_text("auth.login.username")}</label>
<input type="text" id="username" name="username" value="workspace"
       autocomplete="username" autocapitalize="none" spellcheck="false">
<label for="current-password">{ui_text("auth.login.password")}</label>
<input type="password" id="current-password" name="password"
       autocomplete="current-password" required autofocus>
<button type="submit">{ui_text("auth.login.submit")}</button>
</form></body></html>
"""
