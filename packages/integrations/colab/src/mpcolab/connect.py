"""Explicit terminal-only Google authorization of the next numbered Colab slot."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Any

from .plan import discover_ssh_identity
from .profiles import import_verified_adc, receipt_path, verify_profile
from .slots import (Account, AccountError, Registry, load_registry, next_slot, private_directory,
                    registry_from_dict, save_registry, serialize, try_exclusive_lock)

COLAB_CLI_ENV = "COLAB_CLI"
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def google_identity(data: dict) -> dict:
    """Return the OpenID userinfo observed with the given authorized-user credentials."""
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials
    with AuthorizedSession(Credentials.from_authorized_user_info(data)) as session:
        response = session.get(_USERINFO_URL, timeout=15, allow_redirects=False)
        if response.status_code != 200:
            raise AccountError("identity verification failed")
        return response.json()


def resolve_colab_cli(explicit: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    """Return the absolute official `colab` CLI path from the flag, COLAB_CLI, or PATH (symlinks kept)."""
    env = os.environ if env is None else env
    found = explicit or (Path(env[COLAB_CLI_ENV]) if env.get(COLAB_CLI_ENV) else None)
    if found is None:
        located = shutil.which("colab", path=env.get("PATH"))
        found = Path(located) if located else None
    if found is None:
        raise AccountError("official colab CLI not found; pass --colab-cli or set COLAB_CLI")
    if not found.is_absolute():
        raise AccountError("colab CLI path must be absolute")
    return found


def authorize_to_profile(account: Account, expected_email: str | None = None, *,
                         oauth_runner: Callable[..., Any] | None = None,
                         identity_transport: Callable[[dict], dict] | None = None) -> None:
    """Run the official remote OAuth flow on the user's TTY and import the verified ADC profile."""
    from importlib import resources
    from colab_cli.auth import PUBLIC_SCOPES, REMOTE_REDIRECT_URI
    config = json.loads(resources.files("colab_cli").joinpath("oauth_config.json").read_text())
    if account.adc.exists() or receipt_path(account).exists():
        raise AccountError("slot is already authorized; refusing to replace credentials")
    if oauth_runner is None:
        import getpass
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_config(config, list(PUBLIC_SCOPES))
        flow.redirect_uri = REMOTE_REDIRECT_URI
        options = {"prompt": "select_account consent", "token_usage": "remote"}
        if expected_email:
            options["login_hint"] = expected_email
        url, _ = flow.authorization_url(**options)
        with open("/dev/tty", "w") as tty:
            tty.write(f"Connecting slot {account.slot}: open this link on the phone or computer you are using now.\n")
            tty.write("No browser opens on this server or Mac; the link is shown only in this terminal.\n" + url + "\n")
            tty.write("Copy the authorization code from the Google page and paste it back into this terminal; "
                      "no retyping needed.\n")
            tty.flush()
            code = getpass.getpass("Paste the Google authorization code (hidden; never send it to a chat): ",
                                   stream=tty).strip()
        if not code:
            raise AccountError("authorization cancelled")
        flow.fetch_token(code=code)
        creds = flow.credentials
    else:
        creds = oauth_runner(config, list(PUBLIC_SCOPES), expected_email)
    if not creds.refresh_token:
        raise AccountError("Google did not grant an offline refresh token")
    private_directory(account.adc.parent)
    fd, temporary = tempfile.mkstemp(prefix=".authorized-", dir=account.adc.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            data = json.loads(creds.to_json())
            data["type"] = "authorized_user"
            json.dump(data, stream)
        import_verified_adc(account, Path(temporary), expected_email,
                            identity_transport=identity_transport or google_identity)
    finally:
        Path(temporary).unlink(missing_ok=True)


def recover_unpublished_profile(account: Account) -> bool:
    """Return True for a verified unpublished pair; archive incomplete files privately without deleting.

    Only connect's locked, unregistered next slot calls this. Registered
    credentials are never renamed, reauthorized or replaced here.
    """
    present = []
    for path in (account.adc, receipt_path(account)):
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise AccountError("unpublished credential files must be owned 0600 regular files")
        present.append(path)
    if not present:
        return False
    if len(present) == 2:
        try:
            verify_profile(account)
        except AccountError:
            pass
        else:
            return True
    # Preserve partial or invalid artifacts instead of discarding issued credentials.
    archive = Path(tempfile.mkdtemp(prefix=".incomplete-profile-", dir=account.adc.parent))
    os.chmod(archive, 0o700)
    for path in present:
        os.replace(path, archive / path.name)
    return False


def connect(registry_path: Path, *, colab_cli: Path, host_home: Path | None = None,
            authorize: Callable[[Account], None] | None = None) -> Account:
    """Allocate, authorize and publish the next free slot under an exclusive registry lock."""
    private_directory(registry_path.parent)
    with try_exclusive_lock(registry_path.with_suffix(".lock")) as held:
        if not held:
            raise AccountError("another slot connection is in progress")
        existing = load_registry(registry_path) if registry_path.exists() else None
        slot = next_slot(existing)
        root = registry_path.parent / f"slot-{slot}"
        account = Account(f"slot-{slot}", "adc", root / "home",
                          root / "home/.config/colab-cli/sessions.json", root / "keepalive",
                          colab_cli, root / "authorized_user.json", slot=slot,
                          ssh_identity=discover_ssh_identity(host_home or Path.home()))
        registry = Registry((*(existing.accounts if existing else ()), account),
                            existing.default_account if existing else account.account_id,
                            existing.legacy_account if existing else None)
        registry_from_dict(serialize(registry))
        private_directory(root)
        private_directory(account.home)
        print(f"Connecting slot {slot}...", flush=True)
        if not recover_unpublished_profile(account):
            (authorize or authorize_to_profile)(account)
        verify_profile(account)
        save_registry(registry_path, registry)
        print(f"Slot {slot} connected.", flush=True)
        return account
