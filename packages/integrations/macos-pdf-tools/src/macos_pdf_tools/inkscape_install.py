"""Install the Fast PDF extension into Inkscape's user extensions dir and keep Inkscape launchable."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any

from lxml import etree

import mpcore
from mpcore.fs import strip_quarantine, write_file_locked
from mpcore.plugin_manifest import build_wrapper_manifest
from mpcore.process import ProcessResult, run_argv
from mpcore.resource import ResourceSpec, SnapshotLoader

EXTENSION_ASSETS = ("fast_pdf_export.inx", "fast_pdf_export.py")
CONFIG_NAME = "fast_pdf_export.json"
INX_NAMESPACE = "http://www.inkscape.org/namespace/inkscape/extension"
PROBE_SECONDS = 6.0
_QUARANTINE_ATTR = "com.apple.quarantine"
_XATTR = "/usr/bin/xattr"
_CODECS = {".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml"}
_Runner = Callable[..., ProcessResult]


from ._paths import (
    _is_uv_python_site_packages,
    _stable_path,
    _standalone_import_roots_for,
    _uv_python_prefix_index,
)


def _standalone_import_roots() -> list[str]:
    return _standalone_import_roots_for(__file__)


def _strip_quarantine(path: Path, *, runner: _Runner = run_argv) -> bool:
    """Remove `com.apple.quarantine` recursively only when present; True when clean or stripped."""
    ok, _ = strip_quarantine(path, runner=runner)
    return ok


@dataclass
class InkscapeReport:
    status: str = "ok"
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    message: str = ""


def default_extensions_dir(home: Path) -> Path:
    """Inkscape's per-user extensions directory on macOS."""
    return home / "Library" / "Application Support" / "org.inkscape.Inkscape" / "config" / "inkscape" / "extensions"


def bundle_extensions_dir(app: Path) -> Path:
    """Bundled extensions (inkex) inside Inkscape.app."""
    return app / "Contents" / "Resources" / "share" / "inkscape" / "extensions"


def remove_bundle_bytecode(app: Path) -> list[Path]:
    """Delete `__pycache__` dirs inside the signed bundle; written bytecode breaks the seal."""
    root = bundle_extensions_dir(app)
    removed = []
    if root.is_dir():
        for directory in sorted(root.rglob("__pycache__"), reverse=True):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)
                removed.append(directory)
    return removed


def probe(cli: str, runner: _Runner, seconds: float = PROBE_SECONDS) -> str:
    """Run `inkscape --version`: `ok`, `hung` (timed out), or `error` (any other failure)."""
    try:
        result = runner([cli, "--version"], timeout=seconds)
    except OSError:
        return "error"
    if result.timed_out:
        return "hung"
    return "ok" if result.returncode == 0 else "error"


def latest_cask_version_dir(caskroom: Path) -> Path | None:
    """Last `<Caskroom>/inkscape/<version>` directory in sorted order."""
    if not caskroom.is_dir():
        return None
    versions = sorted(entry for entry in caskroom.iterdir() if entry.is_dir() and not entry.name.startswith("."))
    return versions[-1] if versions else None


def _remove_path_safe(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def repair_lockout(app: Path, cask_dir: Path, cli: str, *, runner: _Runner = run_argv) -> list[str]:
    """Recover from a Gatekeeper lockout of the old path and inode.

    Copy the app to a new inode inside the Caskroom (copy first, delete nothing before it
    succeeds), point the brew CLI wrapper at the copy, and replace the /Applications entry
    with a symlink to it. Never probe through the locked /Applications path.
    """
    notes: list[str] = []
    clean = cask_dir / "Inkscape.clean.app"
    staging = clean.with_name(clean.name + ".tmp")
    retired = clean.with_name(clean.name + ".old")
    source = app.resolve() if app.is_symlink() else app
    _strip_quarantine(source, runner=runner)
    for leftover in (staging, retired):
        _remove_path_safe(leftover)
    copied = runner(["/bin/cp", "-R", "-p", str(source), str(staging)], timeout=1800)
    if copied.timed_out or copied.returncode != 0:
        _remove_path_safe(staging)
        raise RuntimeError(f"Copying {source} failed; nothing was changed.")
    if clean.exists() or clean.is_symlink():
        os.rename(clean, retired)
    os.rename(staging, clean)
    wrapper = cask_dir / ".homebrew-command-wrappers" / "inkscape"
    if wrapper.parent.is_dir():
        wrapper.unlink(missing_ok=True)
        script = f'#!/bin/bash\nexec "{clean}/Contents/MacOS/inkscape" "$@"\n'.encode()
        write_file_locked(wrapper, script, file_mode=0o755, already_locked=True)
        notes.append(f"repointed {wrapper}")
    _remove_path_safe(app)
    os.symlink(clean, app)
    _remove_path_safe(retired)
    notes.append(f"{app} now links to a clean copy at {clean}")
    if probe(cli, runner) != "ok":
        notes.append("Inkscape still does not respond; open it once from the Finder.")
    return notes


def check_dependencies(managed_python: Path, app: Path, library_path: str, *, runner: _Runner = run_argv) -> bool:
    """Whether the managed Python imports cairosvg and Inkscape's inkex (no bytecode written)."""
    if not os.access(managed_python, os.X_OK):
        return False
    result = runner(["/usr/bin/env", "PYTHONDONTWRITEBYTECODE=1", f"DYLD_FALLBACK_LIBRARY_PATH={library_path}",
                     f"PYTHONPATH={bundle_extensions_dir(app)}", str(managed_python), "-B", "-c",
                     "import cairosvg, inkex"], timeout=60)
    return not result.timed_out and result.returncode == 0


def _with_extension_id(inx: bytes, extension_id: str) -> bytes:
    """The .inx with its <id> replaced (Inkscape keys remembered export options by this id)."""
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    root = etree.fromstring(inx, parser)
    nodes = root.findall(f"{{{INX_NAMESPACE}}}id")
    if len(nodes) != 1:
        raise ValueError("The packaged .inx must declare exactly one <id>.")
    nodes[0].text = extension_id
    return etree.tostring(root.getroottree(), xml_declaration=True, encoding="UTF-8") + b"\n"


def extension_files(*, managed_python: Path, platform_python: Path, app: Path, library_path: str,
                    extension_id: str | None = None) -> dict[str, bytes]:
    """Extension assets plus the interpreter configuration they read at export time.

    extension_id overrides the packaged generic id (a profile can keep a previously used id).
    """
    files = {name: resources.files("macos_pdf_tools").joinpath("assets", "inkscape", name).read_bytes()
             for name in EXTENSION_ASSETS}
    if extension_id is not None:
        files["fast_pdf_export.inx"] = _with_extension_id(files["fast_pdf_export.inx"], extension_id)
    # Folding runs first in the managed Python (it has inkex's dependencies, so redundant-clip
    # removal works there, as before) with the platform packages on PYTHONPATH.
    config = {"managed_python": str(managed_python), "platform_python": str(platform_python),
              "fold_pythonpath": _standalone_import_roots(), "inkex_path": str(bundle_extensions_dir(app)),
              "library_path": library_path}
    files[CONFIG_NAME] = (json.dumps(config, indent=2) + "\n").encode()
    return files


def sync_inkscape(
    *, app: Path, extensions_dir: Path, managed_python: Path, platform_python: Path, library_path: str,
    cli: str | None, caskroom: Path | None, runner: _Runner = run_argv, dry_run: bool = False,
    extension_id: str | None = None,
) -> InkscapeReport:
    """Clean bundle bytecode, repair a hung CLI, check deps, and install the extension idempotently."""
    report = InkscapeReport()
    if not app.exists():
        report.status = "skipped"
        report.message = "Inkscape is not installed; `mactrl install --cask inkscape` adds it."
        return report
    caches = [] if dry_run else remove_bundle_bytecode(app)
    report.actions += [f"removed {path}" for path in caches]
    executable = app / "Contents" / "MacOS" / "inkscape"
    if os.access(executable, os.X_OK):
        state = probe(cli or str(executable), runner)
        if state == "error":
            report.warnings.append("The Inkscape CLI probe failed (not a hang); lockout repair skipped.")
        elif state == "hung":
            cask_dir = latest_cask_version_dir(caskroom) if caskroom is not None else None
            if cask_dir is None:
                report.warnings.append("Inkscape hangs on launch and no Caskroom copy was found.")
            elif dry_run:
                report.actions.append(f"rebuild a clean Inkscape copy in {cask_dir}")
            else:
                report.actions += repair_lockout(app, cask_dir, cli or str(executable), runner=runner)
    if not check_dependencies(managed_python, app, library_path, runner=runner):
        report.warnings.append("The managed Python cannot import cairosvg and inkex; run `mactrl sync-python`. "
                               "The extension is still installed, but exports will fail.")
    files = extension_files(managed_python=managed_python, platform_python=platform_python, app=app,
                            library_path=library_path, extension_id=extension_id)
    for name, data in files.items():
        target = extensions_dir / name
        if target.is_file() and target.read_bytes() == data:
            continue
        report.actions.append(f"install {target}")
        if not dry_run:
            # Real files, not symlinks: Inkscape discovers extensions by scanning this dir.
            write_file_locked(target, data, file_mode=0o644)
    if report.actions:
        report.status = "changed"
        report.message = "Restart Inkscape to see File > Save a Copy > Fast PDF via cairosvg."
    return report


_MANIFEST_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "inkscape",
        "entrypoint": "macos_pdf_tools.inkscape_install:main",
        "usage": (
            "inkscape-fast-pdf [--wrapper-manifest | sync [--config PATH] [--app PATH] "
            "[--extensions-dir DIR] [--managed-python PATH] [--platform-python PATH] "
            "[--library-path PATH] [--cli PATH] [--caskroom DIR] [--extension-id ID] "
            "[--dry-run] [--json]]"
        ),
    },
)

_MANIFEST_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["cairo"],
    "brew_casks": ["inkscape"],
    "python": ["macos-pdf-tools>=0.1.0", "cairosvg", "lxml", "cssselect"],
    "python_checks": ["import lxml, cssselect"],
}

_MANIFEST_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "inkscape",
        "entrypoint": "macos_pdf_tools.inkscape_install:sync_inkscape",
        "kind": "step",
        "title": "Inkscape Fast-PDF extension",
        "description": "Inkscape Fast-PDF extension and bundle health",
        "argv": ["inkscape-fast-pdf", "sync"],
        "when_installed": "inkscape-fast-pdf",
        "after": "fonts",
        "before": "zsh-plugins",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
)

_MANIFEST_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "inkscape": {
        "argv": ["inkscape-fast-pdf", "sync"],
        "when_installed": "inkscape-fast-pdf",
        "description": "Install/verify Inkscape Fast-PDF extension",
    }
}

_MANIFEST_SPEC: dict[str, Any] = {
    "name": "inkscape-fast-pdf",
    "package": "macos_pdf_tools.inkscape_install",
    "description": "Fast PDF (cairosvg) Inkscape output extension installer, SVG path folder, and lockout repair.",
    "binary": "inkscape-fast-pdf",
    "module": "macos_pdf_tools.inkscape_install",
    "cli_commands": _MANIFEST_COMMANDS,
    "phases": _MANIFEST_PHASES,
    "wrapper_commands": _MANIFEST_WRAPPER_COMMANDS,
    "requires": _MANIFEST_REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return Inkscape Fast-PDF's declarative standalone wrapper manifest (pure data, no I/O)."""
    return build_wrapper_manifest(**_MANIFEST_SPEC)


def _default_brew_prefix() -> Path:
    if Path("/opt/homebrew").is_dir():
        return Path("/opt/homebrew")
    return Path("/usr/local")


def _load_config(path: Path) -> dict[str, Any]:
    codec = _CODECS.get(path.suffix.lower())
    if codec is None:
        raise ValueError(f"expected a .yaml, .yml, .json or .toml config file: {path}")
    loaded = SnapshotLoader(ResourceSpec(path=path, codec=codec)).load().value
    if not isinstance(loaded, Mapping):
        raise ValueError(f"expected a mapping in {path}")
    return dict(loaded)


def main(argv: Sequence[str] | None = None, *, runner: _Runner = run_argv) -> int:
    """Standalone CLI: `--wrapper-manifest` and `sync [--dry-run] [--json]`."""
    parser = argparse.ArgumentParser(prog="macos_pdf_tools.inkscape_install", description=__doc__)
    parser.add_argument("--wrapper-manifest", action="store_true", help="Print the wrapper manifest JSON and exit.")
    sub = parser.add_subparsers(dest="command")

    sync_p = sub.add_parser("sync", help="Install the Fast PDF extension and verify Inkscape health.")
    sync_p.add_argument("--config", type=Path, default=None, help="Optional YAML/JSON/TOML config file.")
    sync_p.add_argument("--app", type=Path, default=None, help="Path to Inkscape.app.")
    sync_p.add_argument("--extensions-dir", type=Path, default=None, help="User extensions directory.")
    sync_p.add_argument("--managed-python", type=Path, default=None, help="Python interpreter with cairosvg.")
    sync_p.add_argument("--platform-python", type=Path, default=None, help="Platform Python interpreter.")
    sync_p.add_argument("--library-path", default=None, help="DYLD_FALLBACK_LIBRARY_PATH directory.")
    sync_p.add_argument("--cli", default=None, help="Path to inkscape CLI binary.")
    sync_p.add_argument("--caskroom", type=Path, default=None, help="Homebrew Caskroom/inkscape directory.")
    sync_p.add_argument("--extension-id", default=None, help="Override extension <id> in fast_pdf_export.inx.")
    sync_p.add_argument("--dry-run", action="store_true", help="Report planned actions without changing files.")
    sync_p.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    uninst_p = sub.add_parser("uninstall", help="Remove installed Fast PDF extension files.")
    uninst_p.add_argument("--extensions-dir", type=Path, default=None, help="User extensions directory.")
    uninst_p.add_argument("--dry-run", action="store_true", help="Report files to remove without deleting.")
    uninst_p.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    args = parser.parse_args(list(argv) if argv is not None else sys.argv[1:])
    if args.wrapper_manifest:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2), flush=True)
        return 0
    if args.command is None:
        parser.error("a subcommand is required (or pass --wrapper-manifest)")
    if args.command == "uninstall":
        ext_dir = args.extensions_dir.expanduser() if args.extensions_dir is not None else default_extensions_dir(Path.home())
        removed: list[str] = []
        for filename in ("fast_pdf_export.inx", "fast_pdf_export.py"):
            target = ext_dir / filename
            if target.exists() or target.is_symlink():
                removed.append(f"remove {target}")
                if not args.dry_run:
                    target.unlink()
        payload = {
            "status": "changed" if removed else "ok",
            "message": "" if removed else "Fast PDF extension is already absent.",
            "actions": removed,
            "warnings": [],
        }
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            for action in removed:
                print(f"would {action}" if args.dry_run else action, flush=True)
            if payload["message"]:
                print(payload["message"], flush=True)
        return 0
    if args.command == "sync":
        try:
            cfg = _load_config(args.config.expanduser()) if args.config is not None else {}
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr, flush=True)
            return 1
        home = Path.home()
        prefix = _default_brew_prefix()
        app = args.app or Path(cfg.get("app", "/Applications/Inkscape.app")).expanduser()
        ext_dir = (args.extensions_dir
                   or (Path(cfg["extensions_dir"]).expanduser() if "extensions_dir" in cfg
                       else default_extensions_dir(home)))
        managed_py = (args.managed_python
                      or Path(cfg.get("managed_python", str(home / ".local" / "bin" / "python3"))).expanduser())
        platform_py = (args.platform_python
                       or Path(cfg.get("platform_python", str(_stable_path(Path(sys.executable))))).expanduser())
        lib_path = args.library_path or str(cfg.get("library_path", str(prefix / "lib")))
        cli = args.cli if args.cli is not None else cfg.get("cli", shutil.which("inkscape"))
        caskroom_val = args.caskroom or (Path(cfg["caskroom"]).expanduser() if "caskroom" in cfg
                                         else prefix / "Caskroom" / "inkscape")
        ext_id = args.extension_id if args.extension_id is not None else cfg.get("extension_id")
        try:
            report = sync_inkscape(
                app=app,
                extensions_dir=ext_dir,
                managed_python=managed_py,
                platform_python=platform_py,
                library_path=lib_path,
                cli=cli,
                caskroom=caskroom_val,
                runner=runner,
                dry_run=args.dry_run,
                extension_id=ext_id,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            if args.json_output:
                print(json.dumps({"status": "failed", "message": str(exc), "actions": [], "warnings": []}), flush=True)
            else:
                print(f"ERROR: {exc}", file=sys.stderr, flush=True)
            return 1
        payload = {
            "status": report.status,
            "message": report.message,
            "actions": list(report.actions),
            "warnings": list(report.warnings),
        }
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            for action in report.actions:
                print(f"would {action}" if args.dry_run else action, flush=True)
            for warning in report.warnings:
                print(f"warning: {warning}", file=sys.stderr, flush=True)
            if report.message:
                print(report.message, flush=True)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
