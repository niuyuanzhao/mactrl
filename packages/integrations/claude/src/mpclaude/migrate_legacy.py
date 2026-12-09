"""Non-destructive, idempotent cutover migration of legacy Claude/CPA/supervisor state.

Each item is copied only when its destination does not exist yet, preserving private modes
(0600 for files holding keys/settings, 0700 for private directories). Legacy files are never
modified or deleted.
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from mpcore.paths import state_dir as _core_state_dir

LEGACY_SUPERVISOR_REL = Path(".local") / "share" / "macosconfigs" / "claude"
LEGACY_WORKSPACE_KEY_REL = Path("Library") / "Application Support" / "workspace" / "explain-hook.key"
LEGACY_MPCLAUDE_REL = Path("Library") / "Application Support" / "mpclaude"
LEGACY_MPGATEWAY_CPA_REL = Path("Library") / "Application Support" / "mpgateway" / "cpa"


@dataclass(frozen=True)
class MigrationReport:
    """Summary of one legacy cutover migration run."""

    copied: tuple[str, ...]
    skipped_existing: tuple[str, ...]
    missing_sources: tuple[str, ...]
    dry_run: bool


def _copy_file_private(src: Path, dst: Path, *, file_mode: int, dir_mode: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dst.parent, dir_mode)
    tmp = dst.parent / f".{dst.name}.migrate-{os.getpid()}"
    try:
        shutil.copy2(src, tmp)
        os.chmod(tmp, file_mode)
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _copy_tree_private(src: Path, dst: Path, *, dir_mode: int) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dst.parent, dir_mode)
    shutil.copytree(src, dst, symlinks=False)
    os.chmod(dst, dir_mode)
    for root, dirs, files in os.walk(dst):
        root_path = Path(root)
        os.chmod(root_path, dir_mode)
        for name in dirs:
            os.chmod(root_path / name, dir_mode)
        for name in files:
            target = root_path / name
            current = stat.S_IMODE(target.stat().st_mode)
            os.chmod(target, current & 0o700 if current & 0o100 else 0o600)


def _migrate_item(src: Path, dst: Path, *, is_dir: bool, file_mode: int, dir_mode: int,
                  dry_run: bool, copied: list[str], skipped: list[str], missing: list[str],
                  record_missing: bool = True) -> None:
    if is_dir:
        if not src.is_dir() or src.is_symlink():
            if record_missing:
                missing.append(str(src))
            return
    else:
        if not src.is_file() or src.is_symlink():
            if record_missing:
                missing.append(str(src))
            return
    try:
        if src.resolve() == dst.resolve():
            return
    except OSError:
        pass
    if dst.exists() or dst.is_symlink():
        skipped.append(str(dst))
        return
    if not dry_run:
        if is_dir:
            _copy_tree_private(src, dst, dir_mode=dir_mode)
        else:
            _copy_file_private(src, dst, file_mode=file_mode, dir_mode=dir_mode)
    copied.append(f"{src} -> {dst}")


def migrate_legacy(
    *,
    home: Path | None = None,
    legacy_root: Path | None = None,
    target_state_dir: Path | None = None,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
) -> MigrationReport:
    """Copy legacy and split-default Claude/CPA/supervisor/explain state if targets are absent.

    ``legacy_root`` is optional: when omitted, only the home-relative stores (supervisor state,
    explain-hook.key, and any files stranded under legacy wrong defaults
    ``~/Library/Application Support/mpclaude`` or ``.../mpgateway/cpa``) are migrated; when given,
    the repo-resident CPA declarations and model baseline are migrated too. Sources are never
    modified or deleted.
    """
    source_env = os.environ if env is None else env
    user_home = Path(home) if home is not None else Path(source_env.get("HOME") or Path.home())
    mp_state = _core_state_dir(
        explicit=target_state_dir,
        env=source_env,
        override_envs=("MPCLAUDE_STATE_DIR",),
        home=user_home,
    )

    copied: list[str] = []
    skipped: list[str] = []
    missing: list[str] = []

    cpa_dir = mp_state / "cpa"
    if legacy_root is not None:
        root = Path(legacy_root).expanduser()
        for filename in ("cpa-upstream-overrides.json", "cpa-auth-policy.json", "cpa-management.env"):
            _migrate_item(root / "docker" / "settings" / filename, cpa_dir / filename,
                          is_dir=False, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                          copied=copied, skipped=skipped, missing=missing)
        _migrate_item(root / "claude" / "model-baseline.json", mp_state / "model-baseline.json",
                      is_dir=False, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                      copied=copied, skipped=skipped, missing=missing)

    legacy_sup = user_home / LEGACY_SUPERVISOR_REL
    target_sup = mp_state / "supervisor"
    for name in ("inventory-attested", "sessions"):
        _migrate_item(legacy_sup / name, target_sup / name,
                      is_dir=True, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                      copied=copied, skipped=skipped, missing=missing)

    _migrate_item(user_home / LEGACY_WORKSPACE_KEY_REL, mp_state / "explain-hook.key",
                  is_dir=False, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                  copied=copied, skipped=skipped, missing=missing)

    # Non-destructive copy-if-absent consolidation from pre-consolidation wrong default dirs.
    wrong_mpclaude = user_home / LEGACY_MPCLAUDE_REL
    if wrong_mpclaude.is_dir() and not wrong_mpclaude.is_symlink():
        _migrate_item(wrong_mpclaude / "model-baseline.json", mp_state / "model-baseline.json",
                      is_dir=False, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                      copied=copied, skipped=skipped, missing=missing, record_missing=False)
        for name in ("inventory-attested", "sessions"):
            _migrate_item(wrong_mpclaude / "supervisor" / name, target_sup / name,
                          is_dir=True, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                          copied=copied, skipped=skipped, missing=missing, record_missing=False)
        for filename in ("cpa-upstream-overrides.json", "cpa-auth-policy.json", "cpa-management.env"):
            _migrate_item(wrong_mpclaude / "cpa" / filename, cpa_dir / filename,
                          is_dir=False, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                          copied=copied, skipped=skipped, missing=missing, record_missing=False)

    wrong_mpgateway_cpa = user_home / LEGACY_MPGATEWAY_CPA_REL
    if wrong_mpgateway_cpa.is_dir() and not wrong_mpgateway_cpa.is_symlink():
        _migrate_item(wrong_mpgateway_cpa / "cliproxyapi-version.json", cpa_dir / "cliproxyapi-version.json",
                      is_dir=False, file_mode=0o600, dir_mode=0o700, dry_run=dry_run,
                      copied=copied, skipped=skipped, missing=missing, record_missing=False)

    return MigrationReport(copied=tuple(copied), skipped_existing=tuple(skipped),
                           missing_sources=tuple(missing), dry_run=dry_run)
