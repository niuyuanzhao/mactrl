"""Container data root layout and the cutover-only migration of the legacy data directory."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from mpcore.fs import file_lock, write_file_locked

from .settings import LegacyMove

# st_flags bit for an iCloud placeholder whose bytes are not on disk (sys/stat.h SF_DATALESS).
SF_DATALESS = 0x40000000
_RECEIPT = ".migration.json"


def data_root_bind_sources(model: Mapping[str, Any], data_root: Path) -> list[str]:
    """Data-root-relative bind sources of a resolved Compose model, in first-seen order."""
    root = Path(os.path.abspath(data_root))
    found: list[str] = []
    services = model.get("services")
    if not isinstance(services, Mapping):
        raise ValueError("Resolved Compose model has no services mapping.")
    for service in services.values():
        for volume in (service or {}).get("volumes") or ():
            if not isinstance(volume, Mapping) or volume.get("type") != "bind":
                continue
            source = volume.get("source")
            if not isinstance(source, str):
                continue
            try:
                relative = Path(os.path.abspath(source)).relative_to(root)
            except ValueError:
                continue
            text = relative.as_posix()
            if text not in ("", ".") and text not in found:
                found.append(text)
    return found


def prepare_data_dirs(data_root: Path, relative_dirs: Iterable[str], *, dry_run: bool = False) -> list[str]:
    """Create the data root, its lock directory and each declared directory (private mode); return new ones."""
    created = []
    for path in (data_root, data_root / ".locks", *(data_root / rel for rel in relative_dirs)):
        if path.is_dir():
            continue
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"{path} exists and is not a directory.")
        created.append(str(path))
        if not dry_run:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return created


StepAction = Literal["move", "clone", "done", "absent", "conflict", "blocked_dataless", "blocked_symlink",
                     "blocked_cross_device"]


class MigrationStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str
    target: str
    action: StepAction
    detail: str = ""


class MigrationPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    legacy_root: str
    data_root: str
    steps: list[MigrationStep]

    @property
    def ready(self) -> bool:
        return all(step.action in ("move", "clone", "done", "absent") for step in self.steps)

    @property
    def pending(self) -> list[MigrationStep]:
        return [step for step in self.steps if step.action in ("move", "clone")]


class MigrationBlockedError(RuntimeError):
    def __init__(self, plan: MigrationPlan) -> None:
        blocked = [f"{step.source}: {step.action} ({step.detail})" for step in plan.steps
                   if step.action not in ("move", "clone", "done", "absent")]
        super().__init__("Legacy data migration is blocked: " + "; ".join(blocked))
        self.plan = plan


def _is_dataless(info: os.stat_result) -> bool:
    if getattr(info, "st_flags", 0) & SF_DATALESS:
        return True
    return stat.S_ISREG(info.st_mode) and info.st_size > 0 and getattr(info, "st_blocks", 1) == 0


def _dataless_entries(root: Path, lstat: Callable[[Path], os.stat_result]) -> int:
    count = 0
    pending = [root]
    while pending:
        current = pending.pop()
        info = lstat(current)
        if _is_dataless(info):
            count += 1
        if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_flags", 0) & SF_DATALESS:
            with os.scandir(current) as entries:
                pending.extend(Path(entry.path) for entry in entries)
    return count


def _tree_inventory(root: Path, lstat: Callable[[Path], os.stat_result] = os.lstat) -> tuple[int, int]:
    """Return ``(regular_file_count, total_regular_file_bytes)`` without following symlinks."""
    files = 0
    total_bytes = 0
    pending = [root]
    while pending:
        current = pending.pop()
        info = lstat(current)
        if stat.S_ISREG(info.st_mode):
            files += 1
            total_bytes += info.st_size
        elif stat.S_ISDIR(info.st_mode):
            with os.scandir(current) as entries:
                pending.extend(Path(entry.path) for entry in entries)
    return files, total_bytes


def _rmtree_force(path: Path) -> None:
    """Remove a staging tree, clearing read-only directory bits if needed."""
    def _on_error(func: Callable[..., Any], failed_path: str, _exc: Any) -> None:
        try:
            parent = os.path.dirname(failed_path)
            if parent and os.path.exists(parent):
                os.chmod(parent, os.lstat(parent).st_mode | 0o700)
            if os.path.exists(failed_path) and not os.path.islink(failed_path):
                os.chmod(failed_path, os.lstat(failed_path).st_mode | 0o700)
            func(failed_path)
        except OSError:
            pass

    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path, onexc=_on_error)


def _strip_tainted_xattrs(root: Path) -> None:
    """Remove macOS FileProvider and quarantine extended attributes from a staged copy."""
    if not hasattr(os, "listxattr") or not hasattr(os, "removexattr"):
        return
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            attrs = os.listxattr(current, follow_symlinks=False)
        except OSError:
            attrs = []
        tainted = [
            attr for attr in attrs
            if attr.startswith("com.apple.fileprovider.") or attr == "com.apple.quarantine"
        ]
        if tainted:
            try:
                for attr in tainted:
                    os.removexattr(current, attr, follow_symlinks=False)
            except PermissionError:
                info = os.lstat(current)
                if not stat.S_ISLNK(info.st_mode):
                    orig_mode = stat.S_IMODE(info.st_mode)
                    os.chmod(current, orig_mode | 0o200)
                    try:
                        for attr in tainted:
                            try:
                                os.removexattr(current, attr, follow_symlinks=False)
                            except FileNotFoundError:
                                pass
                    finally:
                        os.chmod(current, orig_mode)
        try:
            info = os.lstat(current)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(current) as entries:
                pending.extend(Path(entry.path) for entry in entries)


class _DarwinStatFS(ctypes.Structure):
    """macOS 64-bit inode ``struct statfs`` (``__DARWIN_STRUCT_STATFS64`` in ``<sys/mount.h>``)."""

    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


def _fs_type(path: Path) -> str:
    """Filesystem type name of the volume holding ``path`` (``apfs`` on macOS); empty when unknown."""
    if sys.platform != "darwin":
        return ""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        statfs_fn = getattr(libc, "statfs$INODE64", libc.statfs)
        statfs_fn.argtypes = [ctypes.c_char_p, ctypes.POINTER(_DarwinStatFS)]
        statfs_fn.restype = ctypes.c_int
        buf = _DarwinStatFS()
        if statfs_fn(os.fsencode(path), ctypes.byref(buf)) != 0:
            return ""
        return buf.f_fstypename.decode("ascii", errors="ignore").strip().lower()
    except OSError:
        return ""


def _cow_clone_dir(source: Path, staging: Path, *, strict_apfs: bool = False) -> None:
    """APFS copy-on-write clone via ``cp -cRp`` on macOS; strict mode fails closed unless both sides share an APFS volume.

    macOS ``cp -c`` falls back to ``copyfile(2)`` on cross-volume or non-APFS paths, so the strict path verifies the
    filesystem type and volume identity via ``statfs`` before invoking ``/bin/cp -cRp``.
    """
    if strict_apfs:
        target_anchor = _existing_ancestor(staging)
        src_fs = _fs_type(source) if sys.platform == "darwin" else ""
        dst_fs = _fs_type(target_anchor) if sys.platform == "darwin" else ""
        if sys.platform != "darwin" or src_fs != "apfs" or dst_fs != "apfs":
            found = f"{src_fs or sys.platform} -> {dst_fs or sys.platform}" if sys.platform == "darwin" else sys.platform
            raise OSError(
                errno.ENOTSUP,
                f"APFS CoW --clone requires APFS on both source and target (found {found}); "
                "use default move (without --clone) or copy manually",
                str(source),
            )
        if os.lstat(source).st_dev != os.lstat(target_anchor).st_dev:
            raise OSError(
                errno.EXDEV,
                "APFS CoW --clone requires source and target on the same volume; "
                "use default move (without --clone) or copy manually",
                str(source),
            )
    cp_bin = "/bin/cp" if Path("/bin/cp").is_file() else "cp"
    cmd = [cp_bin, "-cRp", str(source), str(staging)] if sys.platform == "darwin" else [cp_bin, "-a", str(source), str(staging)]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        hint = "; use default move (without --clone) or copy manually" if strict_apfs else ""
        raise OSError(errno.EIO, f"APFS COW clone failed ({' '.join(cmd)}): {detail}{hint}", str(source))


def _unique_park_path(legacy_root: Path, source: Path, *, now: int) -> Path:
    try:
        rel = source.relative_to(legacy_root)
    except ValueError:
        rel = Path(source.name)
    candidate = legacy_root / ".migrated" / rel
    if not candidate.exists() and not candidate.is_symlink():
        return candidate
    suffix = f".{now}.{os.getpid()}"
    counter = 0
    while True:
        name = f"{candidate.name}{suffix}" if counter == 0 else f"{candidate.name}{suffix}.{counter}"
        alt = candidate.with_name(name)
        if not alt.exists() and not alt.is_symlink():
            return alt
        counter += 1


def _stage_cow_clone(
    source: Path,
    target: Path,
    *,
    data_root: Path,
    lstat: Callable[[Path], os.stat_result],
    clone_fn: Callable[[Path, Path], None],
) -> None:
    """Clone ``source`` into an atomic staging directory, verify inventory, strip xattrs, and replace ``target``."""
    staging_root = data_root / ".migrate-staging"
    staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        rel_target = target.relative_to(data_root).as_posix().replace("/", "__")
    except ValueError:
        rel_target = target.name
    staging = staging_root / f"{rel_target}.{os.getpid()}"
    if staging.exists() or staging.is_symlink():
        _rmtree_force(staging)

    try:
        src_files, src_bytes = _tree_inventory(source, lstat)
        clone_fn(source, staging)
        _strip_tainted_xattrs(staging)
        dst_files, dst_bytes = _tree_inventory(staging, lstat)
        if (src_files, src_bytes) != (dst_files, dst_bytes):
            raise RuntimeError(
                f"Staged clone verification mismatch for {source}: "
                f"source=({src_files} files, {src_bytes} bytes) vs "
                f"staging=({dst_files} files, {dst_bytes} bytes)."
            )
        os.replace(staging, target)
    except BaseException:
        if staging.exists() or staging.is_symlink():
            _rmtree_force(staging)
        try:
            staging_root.rmdir()
        except OSError:
            pass
        raise

    try:
        staging_root.rmdir()
    except OSError:
        pass


def _relocate_dir(
    source: Path,
    target: Path,
    *,
    legacy_root: Path,
    data_root: Path,
    clock: Callable[[], float],
    lstat: Callable[[Path], os.stat_result],
    rename_fn: Callable[[Path, Path], Any],
    clone_fn: Callable[[Path, Path], None],
) -> tuple[str, Path | None]:
    """Relocate ``source`` to ``target`` via rename, falling back to verified APFS COW clone on EDEADLK/EXDEV."""
    try:
        rename_fn(source, target)
        return "rename", None
    except OSError as exc:
        if exc.errno not in (errno.EDEADLK, errno.EXDEV):
            raise

    _stage_cow_clone(source, target, data_root=data_root, lstat=lstat, clone_fn=clone_fn)
    parked = _unique_park_path(legacy_root, source, now=int(clock()))
    parked.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.rename(source, parked)
    return "cow-clone", parked


def _cloned_receipt_pairs(data_root: Path) -> set[tuple[str, str]]:
    """Return ``(from, to)`` pairs previously settled via non-destructive APFS CoW clone."""
    receipt = data_root / _RECEIPT
    try:
        history = json.loads(receipt.read_bytes())
    except (FileNotFoundError, OSError, ValueError):
        return set()
    if not isinstance(history, list):
        return set()
    pairs: set[tuple[str, str]] = set()
    for run_entry in history:
        if not isinstance(run_entry, Mapping):
            continue
        moved = run_entry.get("moved")
        if not isinstance(moved, list):
            continue
        for item in moved:
            if (
                isinstance(item, Mapping)
                and item.get("method") == "apfs-clone"
                and isinstance(item.get("from"), str)
                and isinstance(item.get("to"), str)
            ):
                pairs.add((item["from"], item["to"]))
    return pairs


def _existing_ancestor(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return Path(path.anchor)


def is_empty_skeleton(path: Path) -> bool:
    """True for a real directory whose whole tree holds only directories (the layout sync prepares).

    Any file, symlink or special entry makes it non-empty; symlinked directories are never followed.
    """
    if path.is_symlink() or not path.is_dir():
        return False
    pending = [path]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    return False
                pending.append(Path(entry.path))
    return True


def _remove_skeleton(path: Path) -> None:
    # Bottom-up rmdir raises ENOTEMPTY, stopping the move, if any entry appeared since the plan was made.
    for current, _, _ in os.walk(path, topdown=False, followlinks=False):
        os.rmdir(current)


def plan_legacy_migration(
    legacy_root: Path, data_root: Path, moves: Sequence[LegacyMove], *,
    lstat: Callable[[Path], os.stat_result] = os.lstat,
    clone: bool = False,
) -> MigrationPlan:
    """Classify every declared move (or APFS CoW clone) using metadata only; never reads file contents or hydrates placeholders."""
    cloned_pairs = _cloned_receipt_pairs(data_root)
    steps = []
    for move in moves:
        source = legacy_root / move.source
        target = data_root / move.target
        source_present = source.exists() or source.is_symlink()
        target_present = target.exists() or target.is_symlink()
        if not source_present:
            action: StepAction
            action, detail = ("done", "already at target") if target_present else ("absent", "nothing to move")
        elif source.is_symlink():
            action, detail = "blocked_symlink", "legacy source is a symlink"
        elif target_present and (str(source), str(target)) in cloned_pairs:
            if clone:
                action, detail = "done", "already cloned (legacy source retained)"
            else:
                action, detail = "conflict", "target was previously settled via --clone (legacy source retained)"
        elif target_present and not is_empty_skeleton(target):
            action, detail = "conflict", "both the legacy source and a non-empty target exist"
        elif (dataless := _dataless_entries(source, lstat)):
            action, detail = "blocked_dataless", f"{dataless} entries are cloud placeholders; download them first"
        elif lstat(source).st_dev != lstat(_existing_ancestor(target)).st_dev:
            detail = (
                "source and target are on different volumes; APFS CoW clone requires the same volume "
                "(use default move or copy manually)"
                if clone
                else "source and target are on different volumes"
            )
            action = "blocked_cross_device"
        elif clone:
            action = "clone"
            detail = (
                "APFS CoW clone replacing empty target skeleton (source retained)"
                if target_present
                else "APFS CoW clone (source retained)"
            )
        else:
            action, detail = "move", "replace empty target skeleton" if target_present else "rename"
        steps.append(MigrationStep(source=str(source), target=str(target), action=action, detail=detail))
    return MigrationPlan(legacy_root=str(legacy_root), data_root=str(data_root), steps=steps)


def apply_legacy_migration(
    legacy_root: Path, data_root: Path, moves: Sequence[LegacyMove], *,
    ensure_stopped: Callable[[], None], clock: Callable[[], float] = time.time,
    lstat: Callable[[Path], os.stat_result] = os.lstat,
    rename_fn: Callable[[Path, Path], Any] = os.rename,
    clone_fn: Callable[[Path, Path], None] | None = None,
    clone: bool = False,
) -> MigrationPlan:
    """Re-plan under the data-root lock, refuse unless every step is safe, relocate or APFS-clone, and persist receipt."""
    data_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(data_root / ".locks" / ".migration.lock"):
        plan = plan_legacy_migration(legacy_root, data_root, moves, lstat=lstat, clone=clone)
        if not plan.ready:
            raise MigrationBlockedError(plan)
        if not plan.pending:
            return plan
        receipt = data_root / _RECEIPT
        try:
            history = json.loads(receipt.read_bytes())
            if not isinstance(history, list):
                raise ValueError
        except FileNotFoundError:
            history = []
        except ValueError:
            raise RuntimeError(f"{receipt} is not a JSON list; refusing to overwrite it.") from None
        ensure_stopped()
        effective_clone = (
            clone_fn
            if clone_fn is not None
            else (lambda src, dst: _cow_clone_dir(src, dst, strict_apfs=clone))
        )
        run_entry: dict[str, Any] = {"at": int(clock()), "legacy_root": str(legacy_root), "moved": []}
        for step in plan.pending:
            source, target = Path(step.source), Path(step.target)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if is_empty_skeleton(target):
                _remove_skeleton(target)
            if clone:
                _stage_cow_clone(source, target, data_root=data_root, lstat=lstat, clone_fn=effective_clone)
                method, parked = "apfs-clone", None
            else:
                method, parked = _relocate_dir(
                    source,
                    target,
                    legacy_root=legacy_root,
                    data_root=data_root,
                    clock=clock,
                    lstat=lstat,
                    rename_fn=rename_fn,
                    clone_fn=effective_clone,
                )
            record: dict[str, Any] = {"from": step.source, "to": step.target, "method": method}
            if parked is not None:
                record["parked"] = str(parked)
            if clone:
                record["source_retained"] = True
            run_entry["moved"].append(record)
            write_file_locked(
                receipt,
                json.dumps([*history, run_entry], indent=2).encode() + b"\n",
                file_mode=0o600,
                already_locked=True,
            )
        return plan_legacy_migration(legacy_root, data_root, moves, lstat=lstat, clone=clone)
