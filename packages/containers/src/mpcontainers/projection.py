"""Project secrets and static files into bind-mounted paths under the container data root."""

from __future__ import annotations

from collections.abc import Sequence
import os
import secrets
import stat
from pathlib import Path
from typing import Literal

from mpcore.credentials import CredentialBroker
from mpcore.fs import ensure_local, file_lock, resolve_within_root, sha256_hex, stat_passive, write_file_locked

from .catalog import default_assets_dir
from .specs import FileProjection, SecretProjection

ProjectionOutcome = Literal["written", "unchanged", "missing", "seeded_exists"]
_ASSET_PREFIX = "asset:"


class ProjectionError(RuntimeError):
    """Raised for unsafe targets or values; messages never include secret material."""


def _token(value: str) -> str:
    # An opaque HTTP token: printable ASCII without quoting, escaping or interpolation characters.
    if not value or any(not 33 <= ord(c) <= 126 or c in "$\"'\\" for c in value):
        raise ProjectionError("The secret must be a literal HTTP token for a dotenv projection.")
    return value


def _private_dir(directory: Path) -> None:
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ProjectionError(f"Projection directory {directory} must be owned by the caller with mode 0700.")
    if stat.S_IMODE(info.st_mode) != 0o700:
        try:
            os.chmod(directory, 0o700)
        except OSError as exc:
            raise ProjectionError(
                f"Projection directory {directory} must be owned by the caller with mode 0700."
            ) from exc
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ProjectionError(f"Projection directory {directory} must be owned by the caller with mode 0700.")


def _current_payload(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            return None
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(1_048_577)
    finally:
        os.close(fd)


def _render(projection: SecretProjection, raw: str) -> bytes:
    if projection.render == "dotenv":
        return f"{projection.dotenv_key}={_token(raw)}\n".encode("ascii")
    return raw.encode("utf-8")


def _valid_generated(projection: SecretProjection, payload: bytes) -> bool:
    if not payload:
        return False
    if projection.render == "raw":
        return bool(payload.strip())
    prefix = f"{projection.dotenv_key}=".encode("ascii")
    if not payload.startswith(prefix) or not payload.endswith(b"\n"):
        return False
    try:
        _token(payload[len(prefix):-1].decode("ascii"))
    except (UnicodeDecodeError, ProjectionError):
        return False
    return True


def _lock_path(data_root: Path, key_text: str) -> Path:
    # Keep locks under data_root/.locks rather than inside the projection directory, which is bind-mounted into
    # containers and must hold only the projected file.
    key = sha256_hex(key_text.encode("utf-8"))
    return data_root / ".locks" / ".projections" / f"{key}.lock"


def project_secret(
    projection: SecretProjection, data_root: Path, *, broker: CredentialBroker, allow_missing: bool = False,
) -> ProjectionOutcome:
    """Resolve or generate one secret and publish it 0600 in a 0700 directory, keeping the inode when unchanged."""
    directory = data_root / projection.target_dir
    target = directory / projection.filename
    with file_lock(_lock_path(data_root, f"{projection.target_dir}/{projection.filename}")):
        if projection.generate_bytes is not None:
            current = _current_payload(target)
            if current is not None and _valid_generated(projection, current):
                return "unchanged"
            payload = _render(projection, secrets.token_hex(projection.generate_bytes))
        else:
            assert projection.secret is not None
            secret = broker.resolve(projection.secret)
            if secret is None:
                if allow_missing or projection.allow_missing:
                    return "missing"
                raise ProjectionError(f"Secret {projection.secret.name} is missing or empty; projection unchanged.")
            payload = _render(projection, secret.reveal())
            if _current_payload(target) == payload:
                return "unchanged"
        _private_dir(directory)
        write_file_locked(target, payload, file_mode=0o600, already_locked=True)
        return "written"


def resolve_file_projection_source(
    source: str,
    *,
    config_dir: Path | None = None,
    assets_dir: Path | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve a FileProjection source string (``asset:<rel>``, absolute, ``~/...``, or config-relative)."""
    if source.startswith(_ASSET_PREFIX):
        rel = source[len(_ASSET_PREFIX):].lstrip("/")
        if not rel:
            raise ProjectionError("Empty asset: projection source.")
        root = assets_dir if assets_dir is not None else default_assets_dir()
        candidate = resolve_within_root(root, rel)
        if not candidate.is_file() and rel.startswith("images/bifrost-housekeeper/"):
            # Fallback to compose/bifrost-housekeeping.sh when referenced under images/bifrost-housekeeper/.
            alt = resolve_within_root(root, f"compose/{Path(rel).name}")
            if alt.is_file():
                return alt
        return candidate
    home_dir = Path.home() if home is None else home
    if source.startswith("~/"):
        return (home_dir / source[2:]).resolve()
    raw = Path(source)
    if raw.is_absolute():
        return raw.resolve()
    if config_dir is not None:
        return (config_dir / raw).resolve()
    return raw.resolve()


def _current_file_bytes_and_mode(path: Path) -> tuple[bytes, int] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(), stat.S_IMODE(info.st_mode)
    finally:
        os.close(fd)


def project_file(
    projection: FileProjection,
    data_root: Path,
    *,
    config_dir: Path | None = None,
    assets_dir: Path | None = None,
    home: Path | None = None,
    dry_run: bool = False,
    allow_missing: bool = False,
) -> ProjectionOutcome:
    """Project one static file into ``{data_root}/{target_rel}`` preserving existing bind-mount inodes.

    When ``projection.seed_only`` is True and the target file already exists, it is left untouched and
    ``"seeded_exists"`` is returned so runtime writers (e.g. Control Panel) remain the sole writer.
    Otherwise uses ``write_file_locked(..., mode="bind_mount_inplace")`` when the target already exists
    and bytes differ, or ``mode="atomic"`` when creating a brand-new target file.
    """
    data_root_real = data_root.resolve() if data_root.exists() else data_root
    target = data_root / projection.target_rel
    # Validate containment against data_root lexically and after resolution.
    if data_root.exists():
        resolve_within_root(data_root_real, projection.target_rel)

    if projection.seed_only and target.exists():
        return "seeded_exists"

    source_path = resolve_file_projection_source(
        projection.source, config_dir=config_dir, assets_dir=assets_dir, home=home,
    )
    if dry_run:
        # Pure dry-run observation: never materialize iCloud dataless placeholders.
        state = stat_passive(source_path)
        if state.status == "dataless":
            return "written"
        if state.status == "missing" or state.is_dir or not source_path.is_file():
            if allow_missing:
                return "missing"
            raise ProjectionError(f"Static file projection source not found: {source_path}")
    else:
        ensure_local(source_path)
        if not source_path.is_file():
            if allow_missing:
                return "missing"
            raise ProjectionError(f"Static file projection source not found: {source_path}")

    payload = source_path.read_bytes()
    current = _current_file_bytes_and_mode(target)
    if current is not None and current[0] == payload and current[1] == projection.file_mode:
        return "unchanged"
    if dry_run:
        return "written"

    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(_lock_path(data_root, f"file:{projection.target_rel}")):
        if projection.seed_only and target.exists():
            return "seeded_exists"
        current = _current_file_bytes_and_mode(target)
        if current is not None and current[0] == payload and current[1] == projection.file_mode:
            return "unchanged"
        if target.exists() and not target.is_symlink():
            if current is not None and current[0] == payload:
                os.chmod(target, projection.file_mode)
                return "written"
            write_file_locked(target, payload, mode="bind_mount_inplace", file_mode=projection.file_mode, already_locked=True)
        else:
            write_file_locked(target, payload, mode="atomic", file_mode=projection.file_mode, already_locked=True)
    return "written"


def project_stack_files(
    projections: Sequence[FileProjection],
    data_root: Path,
    *,
    config_dir: Path | None = None,
    assets_dir: Path | None = None,
    home: Path | None = None,
    dry_run: bool = False,
    allow_missing: bool = False,
) -> dict[str, ProjectionOutcome]:
    """Project every ``FileProjection`` for a stack and return ``target_rel -> outcome``."""
    outcomes: dict[str, ProjectionOutcome] = {}
    for projection in projections:
        outcomes[projection.target_rel] = project_file(
            projection,
            data_root,
            config_dir=config_dir,
            assets_dir=assets_dir,
            home=home,
            dry_run=dry_run,
            allow_missing=allow_missing,
        )
    return outcomes
