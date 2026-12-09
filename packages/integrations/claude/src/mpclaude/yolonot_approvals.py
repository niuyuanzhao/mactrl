"""Prune yolonot `.denied` session markers while preserving `.approved` markers and refusing symlinks."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import errno
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _open_child_dir_nofollow(parent_fd: int, name: str) -> tuple[int | None, str | None]:
    """Open a direct child directory using O_DIRECTORY|O_NOFOLLOW; return (fd, skip_reason)."""
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "error"
    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISDIR(st.st_mode):
        return None, "not_dir"
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=parent_fd), None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            try:
                recheck = os.lstat(name, dir_fd=parent_fd)
                if stat.S_ISLNK(recheck.st_mode):
                    return None, "symlink"
            except OSError:
                pass
            return None, "not_dir"
        return None, "error"


def _open_root_no_symlinks(root_path: Path) -> int | None:
    """Walk every component of root_path via lstat and O_DIRECTORY|O_NOFOLLOW; return fd or None if missing."""
    abs_path = Path(os.path.abspath(os.fspath(root_path)))
    parts = abs_path.parts
    if not parts:
        raise ValueError("data_root must be a non-empty path.")

    fd = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[1:]:
            try:
                st = os.lstat(part, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"data_root must not contain symlink component: {part}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError("data_root must be a directory.")
            try:
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    try:
                        recheck = os.lstat(part, dir_fd=fd)
                        if stat.S_ISLNK(recheck.st_mode):
                            raise ValueError(f"data_root must not contain symlink component: {part}") from None
                    except OSError:
                        pass
                    raise ValueError("data_root must be a directory.") from None
                raise
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def prune_denied_markers(data_root: Path) -> dict[str, Any]:
    """Scan `<data_root>/*/.yolonot/sessions`, refusing symlinks and unlinking only regular `*.denied` files."""
    root_path = Path(data_root)
    if "\0" in os.fspath(root_path):
        raise ValueError("data_root must not contain NUL bytes.")

    removed: list[str] = []
    preserved_approved = 0
    skipped_symlinks = 0
    scanned_dirs = 0
    errors: list[str] = []

    root_fd = _open_root_no_symlinks(root_path)
    if root_fd is None:
        return {
            "data_root": str(root_path),
            "scanned_dirs": 0,
            "removed_count": 0,
            "removed": [],
            "preserved_approved": 0,
            "skipped_symlinks": 0,
            "errors": [],
        }

    try:
        for child_name in sorted(os.listdir(root_fd)):
            child_fd, reason = _open_child_dir_nofollow(root_fd, child_name)
            if child_fd is None:
                if reason == "symlink":
                    skipped_symlinks += 1
                continue
            try:
                yolonot_fd, y_reason = _open_child_dir_nofollow(child_fd, ".yolonot")
                if yolonot_fd is None:
                    if y_reason == "symlink":
                        skipped_symlinks += 1
                    continue
                try:
                    sessions_fd, s_reason = _open_child_dir_nofollow(yolonot_fd, "sessions")
                    if sessions_fd is None:
                        if s_reason == "symlink":
                            skipped_symlinks += 1
                        continue
                    try:
                        scanned_dirs += 1
                        for entry_name in sorted(os.listdir(sessions_fd)):
                            try:
                                entry_stat = os.lstat(entry_name, dir_fd=sessions_fd)
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                errors.append(f"{child_name}/{entry_name}: {exc}")
                                continue
                            if stat.S_ISLNK(entry_stat.st_mode):
                                skipped_symlinks += 1
                                continue
                            if not stat.S_ISREG(entry_stat.st_mode):
                                continue
                            if entry_name.endswith(".approved"):
                                preserved_approved += 1
                                continue
                            if not entry_name.endswith(".denied"):
                                continue
                            # unlink(dir_fd=...) operates on the directory entry itself without
                            # following a leaf symlink and works on mode-0000 regular files.
                            try:
                                os.unlink(entry_name, dir_fd=sessions_fd)
                            except FileNotFoundError:
                                continue
                            except OSError as exc:
                                errors.append(f"{child_name}/{entry_name}: {exc}")
                                continue
                            removed.append(str(root_path / child_name / ".yolonot" / "sessions" / entry_name))
                    finally:
                        os.close(sessions_fd)
                finally:
                    os.close(yolonot_fd)
            finally:
                os.close(child_fd)
    finally:
        os.close(root_fd)

    return {
        "data_root": str(root_path),
        "scanned_dirs": scanned_dirs,
        "removed_count": len(removed),
        "removed": removed,
        "preserved_approved": preserved_approved,
        "skipped_symlinks": skipped_symlinks,
        "errors": errors,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for `python -m mpclaude.yolonot_approvals [--data-root <path>] [--json]`.

    Without ``--json`` it prints one timestamped line only when markers were removed, so a
    WatchPaths-triggered agent leaves no log noise on idle runs.
    """
    parser = argparse.ArgumentParser(
        prog="mpclaude.yolonot_approvals",
        description="Prune regular *.denied yolonot session files while preserving *.approved files.",
    )
    parser.add_argument(
        "--data-root",
        default=os.environ.get("DOCKER_DATA_ROOT") or None,
        help="Container data root containing <service>/.yolonot/sessions directories (default: $DOCKER_DATA_ROOT).",
    )
    parser.add_argument("--json", action="store_true", help="Print the full summary as JSON.")
    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    if not args.data_root:
        parser.error("--data-root is required when DOCKER_DATA_ROOT is unset.")
    summary = prune_denied_markers(Path(args.data_root))
    if args.json:
        print(json.dumps(summary, sort_keys=True), flush=True)
    elif summary["removed_count"]:
        stamp = time.strftime("%m-%d %H:%M:%S")
        print(f"[yolonot-keep-approvals] {stamp} removed {summary['removed_count']} denial records "
              "(approvals kept)", flush=True)
    for error in summary["errors"]:
        print(f"[yolonot-keep-approvals] {error}", file=sys.stderr, flush=True)
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
