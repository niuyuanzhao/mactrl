"""LaunchAgent entrypoint helper for native code-server with macOS dataless materialization."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import ctypes
import json
import os
from pathlib import Path
import sys
from typing import Any

_IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3
_IOPOL_SCOPE_PROCESS = 0
_IOPOL_MATERIALIZE_DATALESS_FILES_ON = 2


def _validate_path_no_nul(path: Path | str, label: str) -> Path:
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError(f"{label} must be a non-empty path without NUL bytes.")
    return Path(raw)


def _validate_non_option_abs_path(path: Path | str, label: str) -> Path:
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError(f"{label} must be a non-empty path without NUL bytes.")
    if raw.startswith("-"):
        raise ValueError(f"{label} must not begin with '-'.")
    abs_path = Path(os.path.abspath(raw))
    if str(abs_path).startswith("-"):
        raise ValueError(f"{label} must not begin with '-'.")
    return abs_path


def enable_dataless_materialization(
    *,
    platform: str | None = None,
    libc_loader: Callable[[], Any] | None = None,
) -> bool:
    """Enable macOS per-process dataless file materialization via setiopolicy_np; no-op returning False off Darwin."""
    active_platform = sys.platform if platform is None else platform
    if active_platform != "darwin":
        return False
    try:
        libc = libc_loader() if libc_loader is not None else ctypes.CDLL(None, use_errno=True)
        set_policy = libc.setiopolicy_np
        get_policy = getattr(libc, "getiopolicy_np", None)
        if hasattr(set_policy, "argtypes"):
            set_policy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
            set_policy.restype = ctypes.c_int
        rc = int(
            set_policy(
                _IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES,
                _IOPOL_SCOPE_PROCESS,
                _IOPOL_MATERIALIZE_DATALESS_FILES_ON,
            )
        )
        if rc != 0:
            return False
        if get_policy is not None:
            if hasattr(get_policy, "argtypes"):
                get_policy.argtypes = [ctypes.c_int, ctypes.c_int]
                get_policy.restype = ctypes.c_int
            after = int(
                get_policy(
                    _IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES,
                    _IOPOL_SCOPE_PROCESS,
                )
            )
            return after == _IOPOL_MATERIALIZE_DATALESS_FILES_ON
        return True
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def build_codeserver_argv(
    codeserver_root: Path,
    config_path: Path,
    workspace_dir: Path,
    *,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Validate native code-server layout and construct the direct `node <root>` argv without a shell wrapper."""
    root = _validate_non_option_abs_path(codeserver_root, "codeserver_root")
    config = _validate_non_option_abs_path(config_path, "config_path")
    workspace = _validate_non_option_abs_path(workspace_dir, "workspace_dir")

    if not root.is_dir():
        raise FileNotFoundError(f"code-server root directory does not exist: {root}")
    node_bin = root / "lib" / "node"
    if not node_bin.is_file() or not os.access(node_bin, os.X_OK):
        raise FileNotFoundError(f"code-server bundled node executable is missing or not executable: {node_bin}")

    validated_extra: list[str] = []
    if isinstance(extra_args, (str, bytes)):
        raise TypeError("extra_args must be a sequence of strings.")
    for item in extra_args:
        if not isinstance(item, str) or "\0" in item:
            raise ValueError("extra_args entries must be strings without NUL bytes.")
        validated_extra.append(item)

    return [
        str(node_bin),
        str(root),
        "--config",
        str(config),
        *validated_extra,
        "--",
        str(workspace),
    ]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mpworkspace.codeserver.codeserver_agent",
        description="Launch native code-server directly through its bundled Node binary.",
    )
    parser.add_argument("--root", required=True, help="Path to the installed code-server package root.")
    parser.add_argument("--config", required=True, help="Path to code-server config.yaml.")
    parser.add_argument("--workspace", required=True, help="Workspace directory passed to code-server.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and print JSON launch plan without execv.")
    parser.add_argument(
        "--skip-materialize",
        action="store_true",
        help="Do not call setiopolicy_np for dataless materialization.",
    )
    parser.add_argument("extra_args", nargs="*", help="Optional extra flags forwarded before workspace_dir.")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    exec_fn: Callable[[str, list[str]], None] = os.execv,
    materialize_fn: Callable[[], bool] = enable_dataless_materialization,
) -> int:
    """CLI entrypoint supporting --dry-run inspection and real os.execv into native code-server."""
    args = _build_parser().parse_args(list(argv) if argv is not None else sys.argv[1:])
    cmd = build_codeserver_argv(
        Path(args.root),
        Path(args.config),
        Path(args.workspace),
        extra_args=args.extra_args,
    )
    materialized = False if args.skip_materialize else bool(materialize_fn())
    if not args.skip_materialize and not args.dry_run:
        # Only this process can report its own I/O policy; the log line is the evidence it took effect.
        state = "on" if materialized else "NOT on: cloud-only files will fail to open"
        print(f"codeserver_agent: dataless materialization {state}", file=sys.stderr, flush=True)
    if args.dry_run:
        print(
            json.dumps(
                {"argv": cmd, "dataless_materialization": materialized},
                sort_keys=True,
            ),
            flush=True,
        )
        return 0
    exec_fn(cmd[0], cmd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
