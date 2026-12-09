"""Build the Accessibility context probe and check the Squirrel surrounding-text patch."""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path

from mpcore.process import ProcessResult, run_argv

SQUIRREL_SOURCE_URL = "https://github.com/rime/squirrel.git"
_SOURCES = Path(__file__).with_name("rime_native_src")

Runner = Callable[..., ProcessResult]


def ax_probe_source() -> Path:
    """Packaged Swift source of the probe that prints focused-element context as JSON."""
    return _SOURCES / "ax_probe.swift"


def squirrel_patch_path() -> Path:
    """Packaged patch that publishes ``surrounding_text_before/after`` as librime session properties."""
    return _SOURCES / "squirrel-surrounding-context.swift.patch"


def ax_probe_build_argv(source: Path, output: Path) -> list[str]:
    """Return the swiftc argv that compiles the probe against AppKit and ApplicationServices."""
    return [
        "xcrun", "-sdk", "macosx", "swiftc", "-O",
        "-framework", "AppKit", "-framework", "ApplicationServices",
        os.fspath(source), "-o", os.fspath(output),
    ]


def _require_success(result: ProcessResult, action: str) -> ProcessResult:
    if result.timed_out:
        raise RuntimeError(f"{action} timed out.")
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise RuntimeError(f"{action} exited {result.returncode}" + (f": {detail[-1][:200]}" if detail else "."))
    return result


def build_ax_probe(output: Path, *, runner: Runner = run_argv, timeout: float = 300.0) -> ProcessResult:
    """Compile the packaged probe to ``output``; a failed or timed-out build raises RuntimeError."""
    output = Path(output)
    if not output.is_absolute():
        raise ValueError("AX probe output must be an absolute path.")
    output.parent.mkdir(parents=True, exist_ok=True)
    return _require_success(runner(ax_probe_build_argv(ax_probe_source(), output), timeout=timeout),
                            "AX probe build")


def check_squirrel_patch(
    workdir: Path, *, runner: Runner = run_argv, source_url: str = SQUIRREL_SOURCE_URL, timeout: float = 300.0,
) -> list[ProcessResult]:
    """Clone upstream Squirrel into an empty scratch directory and apply the packaged patch there.

    The build itself is left to the operator: Squirrel needs submodules and must not replace
    the installed input method by accident.
    """
    workdir = Path(workdir)
    if not workdir.is_absolute():
        raise ValueError("Patch check workdir must be an absolute path.")
    if workdir.is_symlink() or (workdir.exists() and (not workdir.is_dir() or any(workdir.iterdir()))):
        raise ValueError("Patch check workdir must be absent or an empty directory.")
    clone = _require_success(
        runner(["git", "clone", "--depth", "1", source_url, os.fspath(workdir)], timeout=timeout), "Squirrel clone")
    applied = _require_success(
        runner(["patch", "-d", os.fspath(workdir), "-p1", "-i", os.fspath(squirrel_patch_path())], timeout=timeout),
        "Squirrel patch")
    return [clone, applied]
