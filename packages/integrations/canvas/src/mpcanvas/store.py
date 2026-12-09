"""Private user-space Canvas token store (``~/.config/canvas-api`` by default).

Invariants:
  * The token lives only in ``<config_dir>/token``: a 0700 directory and a 0600
    regular file owned by the current user, outside ``~/Documents``, iCloud
    Drive and any git work tree.
  * ``CANVAS_TOKEN``-style environment variables are never read.
  * No public function returns the raw token; callers see a SHA-256 fingerprint.
  * Every message that might echo upstream text is scrubbed of the token.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import urllib.parse
from pathlib import Path
from typing import Any

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.fs import write_file_locked
from mpcore.scoped_fs import open_scoped_regular

CONFIG_DIR_ENV = "CANVAS_API_CONFIG_DIR"
ALLOW_LOCALHOST_ENV = "CANVAS_API_ALLOW_INSECURE_LOCALHOST"
REDACTED = "[REDACTED_CANVAS_TOKEN]"
SET_TOKEN_HINT = "Run `canvas-api set-token` in your own terminal (any directory) to store a Canvas API token."
NOT_CONFIGURED = "Canvas API token is not configured. " + SET_TOKEN_HINT
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9_~./+=-]{12,})", re.IGNORECASE)
_BROKER = CredentialBroker()


class CanvasError(RuntimeError):
    """Sanitized Canvas client or store error carrying a stable ``code`` and optional HTTP status."""

    def __init__(self, message: str, *, status: int | None = None, code: str = "canvas_error") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def default_config_dir() -> Path:
    """Return the token store directory: ``$CANVAS_API_CONFIG_DIR`` or ``~/.config/canvas-api``."""
    override = (os.environ.get(CONFIG_DIR_ENV) or "").strip()
    if override:
        return Path(os.path.expanduser(override))
    return Path.home() / ".config" / "canvas-api"


def token_fingerprint(token: str) -> str:
    """Return the first eight hex digits of the token's SHA-256 digest."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


def scrub_secret(text: str, token: str | None = None) -> str:
    """Replace the raw token, its URL-encoded form and any long Bearer value with a redaction marker."""
    if not text:
        return text
    out = str(text)
    if token:
        out = out.replace(token, REDACTED)
        encoded = urllib.parse.quote(token, safe="")
        if encoded and encoded != token:
            out = out.replace(encoded, REDACTED)
    return _BEARER_RE.sub(lambda match: match.group(1) + REDACTED, out)


def allow_insecure_localhost() -> bool:
    """Report whether plain-HTTP loopback Canvas endpoints are enabled (isolated test servers only)."""
    return os.environ.get(ALLOW_LOCALHOST_ENV) == "1"


def normalize_base_url(base_url: str | None) -> str:
    """Reduce a Canvas base URL to ``scheme://netloc``; only HTTPS (or opted-in HTTP loopback) passes."""
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        raise CanvasError("no Canvas base URL is configured; pass --base-url https://<canvas-host>", code="bad_config")
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
    except ValueError:
        raise CanvasError("base_url must be a valid https:// host", code="bad_config") from None
    if parsed.username is not None or parsed.password is not None:
        raise CanvasError("base_url must not carry credentials", code="bad_config")
    if parsed.scheme == "https" and host:
        return f"https://{parsed.netloc}"
    if allow_insecure_localhost() and parsed.scheme == "http" and host in LOOPBACK_HOSTS:
        return f"http://{parsed.netloc}"
    raise CanvasError("base_url must be a valid https:// host", code="bad_config")


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _check_location(path: Path) -> Path:
    """Reject relative or symlinked store paths and locations synced by iCloud or tracked by git."""
    if not path.is_absolute():
        raise CanvasError("config directory must be an absolute path", code="bad_path")
    if path.is_symlink():
        raise CanvasError("config directory must not be a symlink", code="bad_path")
    resolved = path.resolve()
    home = Path.home()
    for synced in (home / "Documents", home / "Library" / "Mobile Documents"):
        if _is_within(resolved, synced.resolve()):
            raise CanvasError("refusing to store Canvas credentials inside an iCloud-synced folder", code="unsafe_path")
    for ancestor in (resolved, *resolved.parents):
        if (ancestor / ".git").exists():
            raise CanvasError("refusing to store Canvas credentials inside a git repository", code="unsafe_path")
    return path


def _check_dir_stat(st: os.stat_result, *, repair: Path | None = None) -> None:
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise CanvasError("config directory must be a real directory", code="bad_perms")
    if st.st_uid != os.getuid():
        raise CanvasError("config directory must be owned by current user", code="bad_perms")
    if st.st_mode & 0o077:
        if repair is None:
            raise CanvasError("config directory has unsafe permissions (expected 0700)", code="bad_perms")
        os.chmod(repair, 0o700)
        if os.lstat(repair).st_mode & 0o077:
            raise CanvasError("config directory permissions must be 0700", code="bad_perms")


def ensure_private_dir(config_dir: Path | None = None) -> Path:
    """Create (0700) or repair the store directory after location, ownership and type checks."""
    directory = _check_location(config_dir or default_config_dir())
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    _check_dir_stat(os.lstat(directory), repair=directory)
    return directory


def _existing_dir(config_dir: Path) -> Path:
    directory = _check_location(config_dir)
    if not directory.exists():
        raise CanvasError(NOT_CONFIGURED, code="not_configured")
    _check_dir_stat(os.lstat(directory))
    return directory


def _check_private_file(path: Path, st: os.stat_result) -> None:
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise CanvasError(f"{path.name} must be a regular non-symlink file", code="bad_perms")
    if st.st_uid != os.getuid():
        raise CanvasError(f"{path.name} must be owned by current user", code="bad_perms")
    if st.st_mode & 0o077:
        raise CanvasError(f"{path.name} permissions must be 0600 (no group/other access)", code="bad_perms")


def _read_config_text(path: Path) -> str:
    _check_private_file(path, os.lstat(path))
    try:
        fd = open_scoped_regular(path)
    except (OSError, ValueError):
        raise CanvasError(f"{path.name} must be a regular non-symlink file", code="bad_perms") from None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        _check_private_file(path, os.fstat(handle.fileno()))
        return handle.read()


def load_config(config_dir: Path | None = None) -> dict[str, Any]:
    """Load ``config.json`` (base URL, pinned hosts, cached identity); ``base_url`` is None when absent."""
    directory = _check_location(config_dir or default_config_dir())
    cfg_path = directory / "config.json"
    if not cfg_path.exists() and not cfg_path.is_symlink():
        return {"base_url": None, "allowed_hosts": []}
    _existing_dir(directory)
    raw = _read_config_text(cfg_path)
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise CanvasError(f"config.json is invalid JSON: {exc}", code="bad_config") from None
    if not isinstance(parsed, dict):
        raise CanvasError("config.json must be a JSON object", code="bad_config")
    base_url = normalize_base_url(parsed.get("base_url"))
    base_host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    hosts = [h.strip().lower() for h in (parsed.get("allowed_hosts") or []) if isinstance(h, str) and h.strip()]
    if base_host and base_host not in hosts:
        hosts.insert(0, base_host)
    merged = dict(parsed)
    merged["base_url"] = base_url
    merged["allowed_hosts"] = hosts
    return merged


def save_config(cfg: dict[str, Any], config_dir: Path | None = None) -> Path:
    """Atomically write ``config.json`` (0600) without any key that could hold a raw token."""
    directory = ensure_private_dir(config_dir)
    clean = {k: v for k, v in cfg.items() if "token" not in k.lower() or k == "token_fingerprint"}
    clean["base_url"] = normalize_base_url(clean.get("base_url"))
    path = directory / "config.json"
    _write_private(path, json.dumps(clean, ensure_ascii=False, indent=2) + "\n")
    return path


def _write_private(path: Path, content: str) -> None:
    if path.is_symlink():
        raise CanvasError(f"refusing to overwrite symlink {path.name}", code="bad_perms")
    write_file_locked(path, content.encode("utf-8"), mode="atomic", file_mode=0o600)


def _load_token(config_dir: Path | None = None) -> str:
    """Return the stored token for in-package request signing only; never re-export this."""
    directory = _existing_dir(config_dir or default_config_dir())
    path = directory / "token"
    if not path.exists() and not path.is_symlink():
        raise CanvasError(NOT_CONFIGURED, code="not_configured")
    _check_private_file(path, os.lstat(path))
    ref = SecretRef(name="canvas-api-token", source="plain_file", location=str(path), require_mode_0600=True)
    try:
        secret = _BROKER.resolve(ref)
    except (PermissionError, ValueError, OSError):
        raise CanvasError("token failed open-time ownership/permission verification", code="bad_perms") from None
    token = secret.reveal() if secret is not None else ""
    if not token or any(ch.isspace() for ch in token):
        raise CanvasError("stored Canvas token is empty or malformed", code="bad_token")
    return token


def _store_token(directory: Path, token: str, cfg: dict[str, Any]) -> None:
    """Write the token (0600) and its non-secret ``config.json`` record with a fresh timestamp."""
    _write_private(directory / "token", token + "\n")
    save_config({**cfg, "token_fingerprint": token_fingerprint(token),
                 "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, config_dir=directory)

def clear_token(config_dir: Path | None = None) -> dict[str, Any]:
    """Delete the stored token and drop cached identity fields from ``config.json``."""
    directory = _check_location(config_dir or default_config_dir())
    path = directory / "token"
    existed = path.exists() or path.is_symlink()
    if existed:
        path.unlink()
    cfg_path = directory / "config.json"
    if cfg_path.is_file() and not cfg_path.is_symlink():
        cfg = load_config(directory)
        for key in ("token_fingerprint", "user_id", "user_name"):
            cfg.pop(key, None)
        save_config(cfg, config_dir=directory)
    return {"ok": True, "removed": existed, "config_dir": str(directory)}
