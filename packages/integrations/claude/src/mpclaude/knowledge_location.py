"""Knowledge vault location check and iCloud "keep downloaded" maintenance.

The vault root is declared in two places that must agree: the workspace bundle settings
(``knowledge.vault_dir``, read here, never written) and the integration settings. When the vault
lives in an iCloud-synced folder, its root carries the File Provider pin attribute (Finder's
"Keep Downloaded") and evicted placeholders are downloaded again. Placeholder detection reads
metadata only (``SF_DATALESS``) and never opens file contents.
"""

from __future__ import annotations

import os
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from mpcore.fs import stat_passive
from mpcore.plugin_manifest import expand_templates
from mpcore.process import ProcessResult, run_argv

PIN_ATTR = "com.apple.fileprovider.pinned#PX"
PIN_VALUE = "1"
DOWNLOAD_WAIT_S = 60.0
NOTES_DIR = "Vault"

Runner = Callable[..., ProcessResult]


def configured_vault(bundle_settings: Path) -> Path | None:
    """``knowledge.vault_dir`` from the workspace bundle settings file (YAML, JSON or TOML)."""
    text = bundle_settings.read_text(encoding="utf-8")
    doc = tomllib.loads(text) if bundle_settings.suffix == ".toml" else yaml.safe_load(text)
    section = doc.get("knowledge") if isinstance(doc, dict) else None
    value = section.get("vault_dir") if isinstance(section, dict) else None
    if not isinstance(value, str) or not value:
        return None
    expanded = expand_templates(
        value,
        {
            "home": str(Path.home()),
            "config_dir": str(bundle_settings.resolve().parent),
        },
    )
    return Path(expanded).expanduser()


def get_pin(path: Path, runner: Runner = run_argv) -> str | None:
    """Current pin attribute value, or None when absent."""
    result = runner(["/usr/bin/xattr", "-p", PIN_ATTR, str(path)], timeout=10)
    return result.stdout.decode().strip() if result.returncode == 0 else None


def set_pin(path: Path, runner: Runner = run_argv) -> None:
    """Write the pin attribute (Finder "Keep Downloaded")."""
    result = runner(["/usr/bin/xattr", "-w", PIN_ATTR, PIN_VALUE, str(path)], timeout=10)
    if result.returncode != 0:
        raise OSError(f"xattr -w failed with exit code {result.returncode}")


def dataless_files(root: Path) -> list[Path]:
    """Regular files under ``root`` that are iCloud placeholders (metadata only, no hydration)."""
    found: list[Path] = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if not (Path(directory) / name).is_symlink()]
        for name in files:
            path = Path(directory) / name
            if stat_passive(path).status == "dataless":
                found.append(path)
    return found


def pull_local(files: list[Path], *, runner: Runner = run_argv, wait_s: float = DOWNLOAD_WAIT_S,
               sleep: Callable[[float], None] = time.sleep) -> list[Path]:
    """Request each placeholder download (``brctl download``) and return files still dataless after waiting."""
    for path in files:
        runner(["/usr/bin/brctl", "download", str(path)], timeout=30)
    deadline = time.monotonic() + wait_s
    left = list(files)
    while left and time.monotonic() < deadline:
        left = [path for path in left if stat_passive(path).status == "dataless"]
        if left:
            sleep(1.0)
    return left


def sync_vault_location(vault: Path, *, bundle_settings: Path | None, check: bool,
                        runner: Runner = run_argv, wait_s: float = DOWNLOAD_WAIT_S) -> tuple[list[str], list[str]]:
    """Verify the declared vault, create its notes root, pin it and fetch placeholders.

    Returns (changes, problems). With ``check`` the changes are what would be done; problems are
    conditions this step cannot fix (a mismatched declaration, a pin or download that failed).
    """
    changes: list[str] = []
    problems: list[str] = []
    verb = (lambda done, todo: todo) if check else (lambda done, todo: done)
    if bundle_settings is not None:
        declared = configured_vault(bundle_settings)
        if declared is None or declared.resolve() != vault.resolve():
            problems.append(f"workspace knowledge.vault_dir is {declared or '(unset)'}, expected {vault}")
    notes = vault / NOTES_DIR
    if not notes.is_dir():
        if not check:
            notes.mkdir(parents=True, exist_ok=True)
        changes.append(verb(f"created the knowledge vault {notes}", f"would create the knowledge vault {notes}"))
    if not vault.exists():
        return changes, problems
    if get_pin(vault, runner) != PIN_VALUE:
        if check:
            changes.append(f"would set Keep Downloaded on {vault}")
        else:
            set_pin(vault, runner)
            if get_pin(vault, runner) != PIN_VALUE:
                problems.append(f"setting Keep Downloaded on {vault} did not take effect")
            else:
                changes.append("set Keep Downloaded on the vault")
    evicted = dataless_files(vault)
    if evicted:
        if check:
            changes.append(f"would download {len(evicted)} iCloud placeholders")
        else:
            left = pull_local(evicted, runner=runner, wait_s=wait_s)
            changes.append(f"downloaded {len(evicted) - len(left)} iCloud placeholders")
            if left:
                problems.append(f"{len(left)} files were not downloaded within {wait_s:g} seconds")
    return changes, problems


def describe(changes: list[str], problems: list[str]) -> dict[str, Any]:
    """Map a sync outcome to a phase result mapping."""
    if problems:
        return {"status": "failed", "message": "; ".join(problems), "actions": changes}
    return {"status": "changed" if changes else "ok", "actions": changes}
