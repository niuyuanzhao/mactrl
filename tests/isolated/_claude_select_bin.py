"""Build and cache the current repo's pure-Go `claude-select` binary for isolated tests."""

from __future__ import annotations

import atexit
from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

_PLATFORM_ROOT = Path(__file__).resolve().parents[2]
_GO_SRC_DIR = _PLATFORM_ROOT / "native" / "claude-select"
_PACKAGED_ASSETS = _PLATFORM_ROOT / "packages" / "integrations" / "claude" / "src" / "mpclaude" / "assets"


@lru_cache(maxsize=1)
def build_repo_claude_select() -> Path:
    """Compile `native/claude-select` from the working tree into a temporary directory once per test process."""
    override = (os.environ.get("MP_TEST_CLAUDE_SELECT_BIN") or "").strip()
    if override and Path(override).is_file() and os.access(override, os.X_OK):
        return Path(override)
    go_bin = shutil.which("go") or ("/opt/homebrew/bin/go" if os.access("/opt/homebrew/bin/go", os.X_OK) else None)
    if not go_bin or not _GO_SRC_DIR.is_dir():
        raise RuntimeError(f"go toolchain or {_GO_SRC_DIR} is unavailable to build claude-select")
    build_dir = Path(tempfile.mkdtemp(prefix="mp-cs-bin-", dir="/tmp")).resolve()
    atexit.register(lambda: shutil.rmtree(build_dir, ignore_errors=True))
    out_bin = build_dir / "claude-select"
    env = dict(os.environ, CGO_ENABLED="0")
    proc = subprocess.run(
        # A binary built for tests has no launchctl: it could restart the live tmux server.
        [go_bin, "build", "-trimpath", "-ldflags", "-X main.launchctlBin=/usr/bin/false", "-o", str(out_bin), "."],
        cwd=_GO_SRC_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0 or not out_bin.is_file():
        raise RuntimeError(f"failed to build claude-select: {proc.stderr or proc.stdout}")
    return out_bin


def stage_assets_root(parent: Path) -> Path:
    """Create `<parent>/assets-root/mpclaude` pointing at packaged mpclaude assets for `MACTRL_ASSETS_DIR`."""
    root = parent / "assets-root"
    root.mkdir(parents=True, exist_ok=True)
    link = root / "mpclaude"
    if not link.exists() and not link.is_symlink():
        link.symlink_to(_PACKAGED_ASSETS, target_is_directory=True)
    return root
