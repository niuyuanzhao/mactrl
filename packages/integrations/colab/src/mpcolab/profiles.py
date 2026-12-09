"""Identity-verified user ADC profiles; importing or authorizing is never a status side effect."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

from mpcore.fs import write_file_locked
from mpcore.scoped_fs import open_scoped_regular

from .slots import Account, AccountError

IdentityTransport = Callable[[dict], dict]


def _owned_private(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o600


def receipt_path(account: Account) -> Path:
    """Return the identity receipt path that sits beside the slot's ADC file."""
    return account.adc.with_suffix(".identity.json")


def read_private(path: Path) -> dict:
    """Read an owned 0600 regular JSON object file without following symlinks."""
    try:
        if not _owned_private(path.lstat()):
            raise AccountError("credential profile must be an owned 0600 regular file")
        with os.fdopen(open_scoped_regular(path), encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict):
            raise ValueError("credential profile is not an object")
        return data
    except AccountError:
        raise
    except (OSError, ValueError):
        raise AccountError("credential profile is missing or invalid") from None


def digest(data: dict) -> str:
    """Return the SHA-256 hex digest of the canonical JSON encoding of data."""
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_adc(data: dict) -> None:
    """Accept only first-party authorized-user ADC with a refresh token."""
    if data.get("type") != "authorized_user":
        raise AccountError("only authorized user ADC is supported")
    if any(not isinstance(data.get(k), str) or not data[k] for k in ("client_id", "client_secret", "refresh_token")):
        raise AccountError("incomplete ADC")
    if (data.get("universe_domain", "googleapis.com") != "googleapis.com"
            or "service_account_impersonation_url" in data or "quota_project_id" in data):
        raise AccountError("foreign/impersonated/quota-project ADC is not accepted")


def verify_profile(account: Account) -> None:
    """Require the slot ADC file and an identity receipt bound to its digest and account."""
    if account.auth != "adc":
        return
    data = read_private(account.adc)
    validate_adc(data)
    receipt = read_private(receipt_path(account))
    if (receipt.get("adc_sha256") != digest(data)
            or receipt.get("account_id") != account.account_id
            or not isinstance(receipt.get("verified_email"), str)
            or receipt.get("email_verified") is not True):
        raise AccountError("ADC identity receipt does not match account/profile")


def profile_check(account: Account) -> tuple[bool | None, str | None]:
    """Locally check one slot: (True, None), (False, reason), or (None, None) for a Keychain slot. No network."""
    if account.auth != "adc":
        return None, None
    try:
        verify_profile(account)
    except AccountError as exc:
        return False, str(exc)
    return True, None


def load_fixed_credentials(account: Account) -> Any:
    """Load only the identity-bound ADC file, never any ADC discovery source."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    verify_profile(account)
    try:
        credentials = Credentials.from_authorized_user_info(read_private(account.adc))
        if not credentials.valid:
            credentials.refresh(Request())
        return credentials
    except Exception:
        raise AccountError("selected account credentials are unavailable") from None


def import_verified_adc(account: Account, source: Path, expected_email: str | None, *,
                        identity_transport: IdentityTransport) -> None:
    """Import ADC only after the transport observes a verified Google identity; never overwrite."""
    if account.auth != "adc" or (expected_email is not None and "@" not in expected_email):
        raise AccountError("ADC slot and a valid optional expected email are required")
    data = read_private(source)
    data.pop("quota_project_id", None)
    validate_adc(data)
    try:
        who = identity_transport(data)
    except Exception:
        raise AccountError("identity verification failed") from None
    if (who.get("email_verified") is not True
            or (expected_email and str(who.get("email", "")).casefold() != expected_email.casefold())):
        raise AccountError("authorized identity does not match the expected account")
    parent = account.adc.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) != 0o700:
        raise AccountError("ADC directory must be an owned 0700 directory")
    email = str(who.get("email", "")).casefold()
    if "@" not in email:
        raise AccountError("verified identity has no email")
    receipt = {"adc_sha256": digest(data), "account_id": account.account_id,
               "verified_email": email, "email_verified": True}
    targets = (account.adc, receipt_path(account))
    if any(p.exists() or p.is_symlink() for p in targets):
        raise AccountError("profile already exists; refusing to overwrite")
    for path, content in zip(targets, (data, receipt)):
        write_file_locked(path, (json.dumps(content) + "\n").encode("utf-8"),
                          mode="create_exclusive", file_mode=0o600)
