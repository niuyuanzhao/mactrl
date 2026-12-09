"""Shared offline helpers for the Colab tests: temp registries, verified fake profiles, child PYTHONPATH."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import mpcolab
import mpcore
from mpcolab.profiles import import_verified_adc
from mpcolab.slots import Account

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FAKE_COLAB = FIXTURES / "fake_colab.py"
FAKE_MCP_WORKER = FIXTURES / "fake_mcp_worker.py"
FAKE_ADC = {"type": "authorized_user", "client_id": "fake", "client_secret": "fake", "refresh_token": "fake"}


def pythonpath() -> str:
    """Import roots of the packages under test, for child interpreters started by tests."""
    return os.pathsep.join(str(Path(m.__file__).resolve().parents[1]) for m in (mpcolab, mpcore))


def child_env(**extra: str) -> dict[str, str]:
    """A minimal environment for test-spawned children: no caller COLAB_*/GOOGLE_* or live HOME."""
    base = {k: v for k, v in os.environ.items()
            if not k.startswith(("COLAB_", "GOOGLE_", "CLAUDE_")) and k not in {"HOME", "PYTHONPATH"}}
    return {**base, "PYTHONPATH": pythonpath(), "PYTHONDONTWRITEBYTECODE": "1", **extra}


def acct(tmp_path: Path, alias: str = "one", auth: str = "adc", cli: Path = FAKE_COLAB, **kw) -> Account:
    home = tmp_path / alias
    home.mkdir(mode=0o700, exist_ok=True)
    return Account(alias, auth, home, home / "sessions.json", home / "keepalive", cli,
                   home / "adc.json" if auth == "adc" else None, **kw)


def registry_file(tmp_path: Path, accounts, default=None, legacy=None, name: str = "accounts.json") -> Path:
    path = tmp_path / name
    rows = [{k: str(v) if isinstance(v, Path) else v for k, v in a.__dict__.items()} for a in accounts]
    path.write_text(json.dumps({"accounts": rows, "default_account": default, "legacy_account": legacy}))
    path.chmod(0o600)
    return path


def authorize_offline(account: Account, email: str | None = None) -> None:
    """Create a verified ADC profile for account using a synthetic identity observation."""
    source = account.adc.parent / (account.account_id + "-synthetic-source.json")
    source.write_text(json.dumps(FAKE_ADC))
    source.chmod(0o600)
    observed = email or (account.account_id + "@example.test")
    import_verified_adc(account, source, email,
                        identity_transport=lambda _: {"email_verified": True, "email": observed})
    source.unlink()


PYTHON = sys.executable
