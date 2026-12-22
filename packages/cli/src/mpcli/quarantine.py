"""Detect and strip only the `com.apple.quarantine` attribute from app payloads."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mpcore.fs import strip_quarantine_detailed
from mpcore.process import ProcessResult, run_argv

QUARANTINE_ATTR = "com.apple.quarantine"
XATTR = "/usr/bin/xattr"
_Runner = Callable[[Sequence[str]], ProcessResult]


@dataclass(frozen=True)
class QuarantineOutcome:
    """Path-tagged quarantine inspection/removal result."""

    path: Path
    status: Literal["clean", "stripped", "failed"]
    detail: str = ""


def has_quarantine(path: Path, *, runner: _Runner = run_argv) -> bool:
    """Check the path and, for bundles, `Contents/` (where casks usually carry the mark)."""
    resolved = path.absolute()
    targets = (resolved, resolved / "Contents") if (resolved / "Contents").is_dir() else (resolved,)
    return any(
        not (res := runner([XATTR, str(t)])).timed_out and res.returncode == 0
        and QUARANTINE_ATTR in res.stdout.decode("utf-8", errors="replace").splitlines()
        for t in targets
    )


def strip_quarantine(path: Path, *, runner: _Runner = run_argv) -> QuarantineOutcome:
    """Recursively delete the quarantine attribute only when present; never touch other attributes."""
    outcome = strip_quarantine_detailed(path, include_bundle_contents=True, runner=runner)
    if outcome.status == "failed":
        return QuarantineOutcome(path, "clean") if outcome.observation_failed else QuarantineOutcome(
            path, "failed", f"Run manually: xattr -dr {QUARANTINE_ATTR} '{path}'"
        )
    return QuarantineOutcome(path, outcome.status)


def _entries(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []  # unreadable (permissions, vanished): skip it, keep scanning the rest


def cask_quarantine_targets(caskroom: Path) -> list[Path]:
    """Return each `<cask>/<version>/` directory plus the first-level symlink targets inside it."""
    targets: list[Path] = []
    for cask in _entries(caskroom):
        if cask.name.startswith(".") or cask.is_symlink() or not cask.is_dir():
            continue
        for version in _entries(cask):
            # Hidden entries such as `.metadata` are Homebrew bookkeeping, not payloads.
            if version.name.startswith(".") or version.is_symlink() or not version.is_dir():
                continue
            targets.append(version)
            for entry in _entries(version):
                if entry.name.startswith(".") or not entry.is_symlink():
                    continue
                try:
                    link = Path(entry.readlink())
                except OSError:
                    continue
                target = link if link.is_absolute() else version / link
                if target.exists():
                    targets.append(target)
    return targets
