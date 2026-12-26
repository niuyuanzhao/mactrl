"""Numbered Colab account slot registry.

The registry is metadata only: per-slot HOME, sessions file, keepalive state
directory, CLI path and credential *paths*. Credentials stay in each slot's
private profile. Nothing here performs network or authentication work.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import re
import stat

from mpcore.fs import file_lock, write_file_locked

ALIAS_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
SLOT_RE = re.compile(r"slot-[1-9][0-9]*\Z")
SESSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
COMMAND_RE = re.compile(r"[a-z][a-z0-9-]*\Z")

REGISTRY_ENV = "COLAB_ACCOUNTS_FILE"
_DEFAULT_REGISTRY = Path(".config/colab-accounts/registry.json")
_FIELDS = frozenset({"account_id", "auth", "home", "sessions", "keepalive_dir", "cli", "adc",
                     "oauth_config", "slot", "ssh_identity"})
_SYMLINK_ALLOWED = frozenset({"cli", "oauth_config"})
# Directory that holds the installed mpcolab package (a source tree or a Homebrew libexec).
_SOURCE_ROOT = Path(__file__).resolve().parent.parent


class AccountError(ValueError):
    """A credential-free, fail-closed account configuration error."""


@dataclass(frozen=True)
class Account:
    account_id: str
    auth: str
    home: Path
    sessions: Path
    keepalive_dir: Path
    cli: Path
    adc: Path | None = None
    oauth_config: Path | None = None
    slot: int = 0  # 0 only for in-memory fixtures; the registry assigns stable positive slots.
    ssh_identity: Path | None = None  # Private-key path only; key material is never copied.

    def __post_init__(self) -> None:
        if type(self.slot) is not int or self.slot < 0:
            raise AccountError("invalid slot number")
        if not isinstance(self.account_id, str) or not (
                ALIAS_RE.fullmatch(self.account_id) or SLOT_RE.fullmatch(self.account_id)):
            raise AccountError("invalid account alias")
        if self.auth not in {"adc", "oauth2"}:
            raise AccountError("invalid account auth backend")
        for field in (self.home, self.sessions, self.keepalive_dir, self.cli):
            if not isinstance(field, Path) or not field.is_absolute():
                raise AccountError("account paths must be absolute")
        if self.auth == "adc" and (not self.adc or not self.adc.is_absolute()):
            raise AccountError("ADC account requires an absolute credential path")
        if self.auth == "oauth2" and self.adc is not None:
            raise AccountError("OAuth2 account cannot bind ADC")
        if self.oauth_config is not None and not self.oauth_config.is_absolute():
            raise AccountError("OAuth config must be absolute")
        if self.ssh_identity is not None:
            if not isinstance(self.ssh_identity, Path) or not self.ssh_identity.is_absolute():
                raise AccountError("SSH identity must be an absolute path")
            if self.ssh_identity.suffix == ".pub":
                raise AccountError("SSH identity must name the private-key path")


@dataclass(frozen=True)
class Registry:
    accounts: tuple[Account, ...]
    default_account: str | None = None
    legacy_account: str | None = None
    retired_slots: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        # Entries without a slot gain one in their existing order; account_id,
        # paths, SSH identity and pending probes stay unchanged.
        used = {a.slot for a in self.accounts if a.slot > 0}
        if len(used) != sum(a.slot > 0 for a in self.accounts):
            raise AccountError("duplicate slot number")
        if any(type(slot) is not int or slot <= 0 for slot in self.retired_slots):
            raise AccountError("retired slots must be positive integers")
        retired = set(self.retired_slots)
        if len(retired) != len(self.retired_slots) or used & retired:
            raise AccountError("retired slots must be unique and cannot be active")
        object.__setattr__(self, "retired_slots", tuple(sorted(retired)))
        used.update(retired)
        assigned = []
        next_free = 1
        for account in self.accounts:
            if account.slot == 0:
                while next_free in used:
                    next_free += 1
                account = replace(account, slot=next_free)
                used.add(next_free)
            assigned.append(account)
        object.__setattr__(self, "accounts", tuple(assigned))
        if not self.accounts or len({a.account_id for a in self.accounts}) != len(self.accounts):
            raise AccountError("registry needs unique accounts")
        if sum(a.auth == "oauth2" for a in self.accounts) > 1:
            raise AccountError("the fixed legacy Keychain slot can bind only one registry account")
        for field in ("home", "sessions", "keepalive_dir", "adc"):
            paths = [getattr(a, field).resolve() for a in self.accounts if getattr(a, field) is not None]
            if len(set(paths)) != len(paths):
                raise AccountError("accounts must not share credential/state paths")
        ids = {a.account_id for a in self.accounts}
        for name in (self.default_account, self.legacy_account):
            if name is not None and name not in ids:
                raise AccountError("registry references unknown account")

    def resolve(self, alias: str | None = None) -> Account:
        if alias is not None:
            if not isinstance(alias, str) or not ALIAS_RE.fullmatch(alias):
                raise AccountError("invalid account alias")
            matches = [a for a in self.accounts if a.account_id == alias]
        elif self.default_account:
            matches = [a for a in self.accounts if a.account_id == self.default_account]
        elif len(self.accounts) == 1:
            matches = list(self.accounts)
        else:
            raise AccountError("account is required because multiple accounts are configured")
        if len(matches) != 1:
            raise AccountError("unknown account" if alias else "account is required")
        return matches[0]

    def slot_ids(self) -> tuple[int, ...]:
        return tuple(a.slot for a in self.accounts)

    def resolve_slot(self, slot: int | str) -> Account:
        try:
            value = int(str(slot).removeprefix("slot-"))
        except (TypeError, ValueError):
            raise AccountError("invalid account slot") from None
        matches = [a for a in self.accounts if a.slot == value]
        if len(matches) != 1:
            raise AccountError("unknown account slot")
        return matches[0]


def default_registry_path(env: Mapping[str, str] | None = None) -> Path:
    """Return COLAB_ACCOUNTS_FILE or $HOME/.config/colab-accounts/registry.json from env."""
    env = os.environ if env is None else env
    return Path(env.get(REGISTRY_ENV) or str(Path(env.get("HOME", str(Path.home()))) / _DEFAULT_REGISTRY))


def _private_path(value: object, name: str) -> Path:
    if not isinstance(value, str) or not value:
        raise AccountError(f"{name} must be a path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise AccountError(f"{name} must be an absolute path")
    # Console entry points intentionally use stable symlinks. Credential and
    # state paths must not: otherwise two profiles can alias one file.
    if name not in _SYMLINK_ALLOWED and path != path.resolve():
        raise AccountError(f"{name} must be an absolute non-symlink path")
    if name not in _SYMLINK_ALLOWED and (
            path == _SOURCE_ROOT or _SOURCE_ROOT in path.parents
            or any((parent / ".git").exists() for parent in (path, *path.parents))):
        raise AccountError("credentials and account state must live outside source trees")
    return path


def _account(raw: object) -> Account:
    if not isinstance(raw, dict):
        raise AccountError("account entry must be an object")
    if set(raw) - _FIELDS:
        raise AccountError("unknown account registry field")

    def optional_path(name: str) -> Path | None:
        return None if raw.get(name) is None else _private_path(raw.get(name), name)

    return Account(
        account_id=raw.get("account_id"), auth=raw.get("auth"),
        home=_private_path(raw.get("home"), "home"),
        sessions=_private_path(raw.get("sessions"), "sessions"),
        keepalive_dir=_private_path(raw.get("keepalive_dir"), "keepalive_dir"),
        cli=_private_path(raw.get("cli"), "cli"),
        adc=optional_path("adc"), oauth_config=optional_path("oauth_config"),
        ssh_identity=optional_path("ssh_identity"),
        slot=raw.get("slot", 0),
    )


def registry_from_dict(raw: object) -> Registry:
    """Validate a decoded registry document and build the Registry."""
    if not isinstance(raw, dict) or set(raw) - {"accounts", "default_account", "legacy_account", "retired_slots"}:
        raise AccountError("invalid account registry")
    entries = raw.get("accounts")
    if not isinstance(entries, list):
        raise AccountError("registry accounts must be an array")
    retired = raw.get("retired_slots", [])
    if not isinstance(retired, list):
        raise AccountError("registry retired_slots must be an array")
    return Registry(tuple(_account(item) for item in entries), raw.get("default_account"), raw.get("legacy_account"),
                    tuple(retired))


def load_registry(path: Path | None = None, *, env: Mapping[str, str] | None = None) -> Registry:
    """Load an owned 0600 non-symlink registry file; fail closed on anything else."""
    raw_path = path or default_registry_path(env)
    if not raw_path.exists():
        raise AccountError("Colab account registry is not configured")
    checked = _private_path(str(raw_path), "registry")
    try:
        st = checked.stat()
        if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600 or not checked.is_file():
            raise AccountError("registry must be an owned 0600 regular file")
        return registry_from_dict(json.loads(checked.read_text(encoding="utf-8")))
    except AccountError:
        raise
    except (OSError, ValueError):
        raise AccountError("invalid or unreadable account registry") from None


def next_slot(registry: Registry | None) -> int:
    """Return the lowest positive number available for both a slot and its generated account ID."""
    used = {*registry.slot_ids(), *registry.retired_slots} if registry else set()
    ids = {account.account_id for account in registry.accounts} if registry else set()
    slot = 1
    while slot in used or f"slot-{slot}" in ids:
        slot += 1
    return slot


def serialize(registry: Registry) -> dict:
    """Return the JSON document for registry (paths as strings, explicit slots)."""
    document = {"accounts": [{k: str(v) if isinstance(v, Path) else v for k, v in asdict(a).items()}
                             for a in registry.accounts],
                "default_account": registry.default_account, "legacy_account": registry.legacy_account}
    if registry.retired_slots:
        document["retired_slots"] = list(registry.retired_slots)
    return document


def private_directory(path: Path) -> None:
    """Create path as 0700 and require an owned, non-symlink, 0700 directory."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (path.is_symlink() or path.resolve() != path or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o777 != 0o700):
        raise AccountError("account directory must be owned, non-symlink and 0700")


def save_registry(path: Path, registry: Registry) -> None:
    """Validate and atomically replace the 0600 registry file inside a private directory."""
    content = serialize(registry)
    registry_from_dict(content)
    if not path.is_absolute() or path.resolve() != path:
        raise AccountError("registry path must be absolute and non-symlink")
    private_directory(path.parent)
    if path.exists():
        load_registry(path)
    data = (json.dumps(content, indent=2) + "\n").encode("utf-8")
    write_file_locked(path, data, mode="atomic", file_mode=0o600)


@contextmanager
def try_exclusive_lock(path: Path) -> Iterator[bool]:
    """Yield True while holding a non-blocking exclusive flock on path, False if another holder has it."""
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(path, blocking=False))
        except BlockingIOError:
            yield False
            return
        yield True


class SlotRegistry:
    """Numbered-slot view of the account registry for status consumers; re-read on every call."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> Registry:
        """Load the registry file (fail closed like :func:`load_registry`)."""
        return load_registry(self.path)

    def list_slots(self) -> tuple[tuple[int, ...], int | None]:
        """Sorted slot numbers and the default slot (named default or the only account), else None."""
        registry = self.load()
        default = None
        if registry.default_account:
            default = registry.resolve(registry.default_account).slot
        elif len(registry.accounts) == 1:
            default = registry.accounts[0].slot
        return tuple(sorted(registry.slot_ids())), default

    def resolve(self, slot: int | None = None) -> tuple[int, str]:
        """(slot number, account id) for an explicit slot or the registry default; never fails over."""
        account = self.account(slot)
        return account.slot, account.account_id

    def account(self, slot: int | None = None) -> Account:
        """The registry account bound to ``slot`` (or the default account)."""
        registry = self.load()
        return registry.resolve_slot(slot) if slot is not None else registry.resolve()
