"""Run exact-anchor mutations against disposable copies of the platform tree."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import stat
import sys
import tempfile
import time
import tomllib
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from mpcore.process import ProcessResult

_HERE = Path(__file__).resolve().parent
_PLATFORM = _HERE.parents[1]
_MANIFESTS = (
    "gateway_routing_offload", "workspace_security_terminal", "documents_integrations",
    "claude_tmux_hooks", "integrations_host_ops", "web_client_state_machines",
)
_IGNORED = frozenset({".git", ".venv", ".pytest_cache", ".ruff_cache", ".mypy_cache", "__pycache__",
                      "node_modules", ".build", ".DS_Store", ".env"})
_RESERVED = frozenset({"HOME", "PATH", "TMPDIR", "TMP", "TEMP", "PWD", "TMUX", "TMUX_TMPDIR",
                       "VIRTUAL_ENV", "MP_TEST_HOST_GUARD", "NODE_PATH", "NODE_OPTIONS"})


@dataclass(frozen=True)
class MutationCase:
    name: str
    rel_path: str
    anchor: str
    replacement: str
    test_args: Sequence[str]
    runner: Literal["pytest", "node"] = "pytest"
    env: Mapping[str, str] | None = None


@dataclass(frozen=True)
class Manifest:
    name: str
    target_roots: tuple[str, ...]
    cases: tuple[MutationCase, ...]


@dataclass(frozen=True)
class RunSummary:
    name: str
    killed: int
    controls: int
    seconds: float


class MutationError(RuntimeError):
    """The manifest, isolation contract, or mutant result was invalid."""


def _relative(path: str) -> Path:
    rel = Path(path)
    if rel.is_absolute() or rel == Path(".") or ".." in rel.parts:
        raise MutationError(f"expected a confined relative path, got {path!r}")
    return rel


def _ignore(directory: str, names: list[str]) -> set[str]:
    ignored = _IGNORED.intersection(names)
    for name in set(names) - ignored:
        if (Path(directory) / name).is_symlink():
            raise MutationError(f"source overlay cannot contain symlinks: {Path(directory) / name}")
    return ignored


def _hash_targets(root: Path, targets: tuple[Path, ...]) -> dict[Path, bytes]:
    hashes = {}
    for target in targets:
        base = root / target
        if not base.is_dir() or base.resolve() != base:
            raise MutationError(f"invalid target directory: {target}")
        for directory, dirs, files in os.walk(base, onerror=_raise_walk_error):
            ignored = _ignore(directory, dirs + files)
            dirs[:] = [name for name in dirs if name not in ignored]
            for name in set(files) - ignored:
                path = Path(directory) / name
                if not path.is_file():
                    raise MutationError(f"target is not a regular file: {path}")
                hashes[path.relative_to(root)] = hashlib.sha256(path.read_bytes()).digest()
    return hashes


def _raise_walk_error(error: OSError) -> None:
    raise error


def _verify_hashes(expected: dict[Path, bytes], actual: dict[Path, bytes], context: str) -> None:
    changed = sorted(path for path in expected.keys() | actual.keys() if expected.get(path) != actual.get(path))
    if changed:
        raise MutationError(f"{context}: SHA-256 mismatch ({len(changed)} paths): {', '.join(map(str, changed[:8]))}")


def _write_overlay(path: Path, contents: bytes) -> None:
    # Replace, never truncate: a test must not be able to redirect our write through a link.
    if path.parent.resolve(strict=True) != path.parent:
        raise MutationError(f"private source directory became a symlink: {path.parent}")
    mode = stat.S_IMODE(path.lstat().st_mode)
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            staging = Path(handle.name)
            handle.write(contents)
            os.fchmod(handle.fileno(), mode)
        staging.replace(path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def _python_roots(tree: Path, targets: tuple[Path, ...]) -> tuple[Path, ...]:
    project = tree / "pyproject.toml"
    roots = [tree / rel for rel in targets]
    if project.is_file():
        options = tomllib.loads(project.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {})
        roots.extend(tree / _relative(rel) for rel in options.get("ini_options", {}).get("pythonpath", []))
    return tuple(dict.fromkeys(roots))


def _python_module(target: Path, roots: tuple[Path, ...]) -> str:
    for root in roots:
        if target.suffix == ".py" and target.is_relative_to(root):
            parts = target.relative_to(root).with_suffix("").parts
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            if parts and all(part.isidentifier() for part in parts):
                return ".".join(parts)
    raise MutationError(f"cannot derive the Python module for {target}")


def _command_environment(case: MutationCase, scratch: Path, roots: tuple[Path, ...]) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE") if key in os.environ}
    for key, value in (case.env or {}).items():
        if key in _RESERVED or key.startswith(("XDG_", "PYTHON", "PYTEST", "MUTATION_", "DYLD_", "LD_")):
            raise MutationError(f"{case.name}: reserved environment key {key!r}")
        env[key] = value
    env.update({
        "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"),
        "XDG_CONFIG_HOME": str(scratch / "config"), "XDG_CACHE_HOME": str(scratch / "cache"),
        "XDG_DATA_HOME": str(scratch / "data"), "XDG_STATE_HOME": str(scratch / "state"),
        "TMUX_TMPDIR": str(scratch / "tmp"), "MP_TEST_HOST_GUARD": "on",
        "PYTHONPATH": os.pathsep.join(map(str, (scratch, *roots))), "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    })
    return env


def _validated_cases(manifest: Manifest, tree: Path,
                     hashes: dict[Path, bytes]) -> Iterator[tuple[MutationCase, Path, bytes, bytes]]:
    names = set()
    for case in manifest.cases:
        path = _relative(case.rel_path)
        if not case.name or case.name in names:
            raise MutationError(f"missing or duplicate case name: {case.name!r}")
        names.add(case.name)
        if path not in hashes or case.runner not in ("pytest", "node"):
            raise MutationError(f"{case.name}: target outside declared sources or unsupported test runner")
        if (not case.test_args or isinstance(case.test_args, str)
                or any(arg.startswith("-") or not (tree / _relative(arg.split("::", 1)[0])).exists()
                       for arg in case.test_args)):
            raise MutationError(f"{case.name}: pass explicit, overlay-relative test selectors")
        original = (tree / path).read_bytes()
        anchor, replacement = case.anchor.encode(), case.replacement.encode()
        if not anchor or anchor == replacement:
            raise MutationError(f"{case.name}: edit must have a nonempty anchor and change its contents")
        occurrences = original.count(anchor)
        if occurrences != 1:
            raise MutationError(f"{case.name}: anchor occurs {occurrences} times; expected exactly once")
        yield case, tree / path, original, original.replace(anchor, replacement, 1)


def _run_case(case: MutationCase, target: Path, source: Path, scratch: Path, roots: tuple[Path, ...],
              run_argv: Callable[..., ProcessResult], timeout: float, *, control: bool) -> None:
    tree = scratch / "tree"
    report_path = scratch / "report.json"
    report_path.unlink(missing_ok=True)
    report_path.with_suffix(".json.loaded").unlink(missing_ok=True)
    env = _command_environment(case, scratch, roots)
    env.update(MUTATION_TARGET=str(target), MUTATION_LIVE=str(source), MUTATION_REPORT=str(report_path))
    if case.runner == "pytest":
        env["MUTATION_MODULE"] = _python_module(target, roots)
        config = tree / "pyproject.toml"
        if not config.is_file():
            config = scratch / "pytest.ini"
            config.write_text("[pytest]\n", encoding="utf-8")
        argv = [sys.executable, "-m", "pytest", "-c", str(config), f"--rootdir={tree}", "-q", "-o", "addopts=",
                "-o", "pythonpath=", "-o", f"cache_dir={scratch / 'pytest-cache'}", "--color=no", "-p", "_pytest_observer"]
    else:
        observer = str(scratch / "_node_observer.mjs")
        argv = ["node", "--import", observer, "--test", "--test-reporter", observer]
    result = run_argv([*argv, *case.test_args], cwd=tree, env=env, timeout=timeout)
    output = (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace").strip()
    run = "negative control" if control else "mutant"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    except (UnicodeError, json.JSONDecodeError) as error:
        raise MutationError(f"{case.name}: invalid {run} (malformed test observer report)\n{output}") from error
    if result.timed_out:
        raise MutationError(f"{case.name}: invalid {run} (timed out after {timeout:g}s)\n{output}")
    if not isinstance(report, dict) or report.get("provenance") is not True or report.get("invalid") is not False:
        raise MutationError(f"{case.name}: invalid {run} (test infrastructure error or missing overlay provenance)\n{output}")
    if control:
        if result.returncode != 0 or report.get("passed", 0) < 1:
            raise MutationError(f"{case.name}: negative control must pass (exit {result.returncode})\n{output}")
    elif result.returncode == 0:
        raise MutationError(f"{case.name}: mutant survived\n{output}")
    elif result.returncode != 1 or report.get("assertions", 0) < 1:
        raise MutationError(f"{case.name}: invalid kill (exit {result.returncode}; no clean test assertion)\n{output}")


def run_manifest(manifest: Manifest, source: Path = _PLATFORM, *, timeout: float = 90.0) -> RunSummary:
    """Verify one manifest; all test processes run against scratch sources and tests."""
    start = time.monotonic()
    if not manifest.target_roots or not manifest.cases:
        raise MutationError(f"{manifest.name}: empty manifest")
    source = source.resolve(strict=True)
    targets = tuple(map(_relative, manifest.target_roots))
    expected = _hash_targets(source, targets)
    # Load the trusted launcher outside the overlay so a mutant cannot alter runner behavior.
    run_argv = runpy.run_path(str(_PLATFORM / "packages/core/src/mpcore/process.py"))["run_argv"]
    controls = set()
    with tempfile.TemporaryDirectory(prefix="platform-mutation-") as directory:
        scratch = Path(directory).resolve()
        tree = scratch / "tree"
        shutil.copytree(source, tree, ignore=_ignore)
        _verify_hashes(expected, _hash_targets(tree, targets), "source overlay")
        for observer in ("_pytest_observer.py", "_node_observer.mjs"):
            shutil.copyfile(_HERE / observer, scratch / observer)
        for private_dir in ("home", "tmp", "config", "cache", "data", "state"):
            (scratch / private_dir).mkdir()
        roots = _python_roots(tree, targets)
        for case, target, original, mutant in tuple(_validated_cases(manifest, tree, expected)):
            command = (case.runner, tuple(case.test_args), tuple(sorted((case.env or {}).items())))
            comment = b"#" if case.runner == "pytest" else b"//"
            edits = [(False, mutant)]
            if command not in controls:
                edits.insert(0, (True, original + b"\n" + comment + b" mutation negative control\n"))
            for control, contents in edits:
                _verify_hashes(expected, _hash_targets(source, targets), "before " + case.name)
                try:
                    _verify_hashes(expected, _hash_targets(tree, targets), "before private " + case.name)
                    _write_overlay(target, contents)
                    _run_case(case, target, source, scratch, roots, run_argv, timeout, control=control)
                finally:
                    try:
                        _write_overlay(target, original)
                        _verify_hashes(expected, _hash_targets(tree, targets), "after private " + case.name)
                    finally:
                        _verify_hashes(expected, _hash_targets(source, targets), "after " + case.name)
                if control:
                    controls.add(command)
    return RunSummary(manifest.name, len(manifest.cases), len(controls), time.monotonic() - start)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the requested checked-in manifest(s), returning nonzero on a failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, choices=(*_MANIFESTS, "all"))
    args = parser.parse_args(argv)
    names = _MANIFESTS if args.manifest == "all" else (args.manifest,)
    start = time.monotonic()
    summaries = []
    sys.modules.setdefault("runner", sys.modules[__name__])  # local imports under python -I
    for name in names:
        try:
            manifest = runpy.run_path(str(_HERE / f"mut_{name}.py"))["MANIFEST"]
            summary = run_manifest(manifest)
        except (MutationError, OSError) as error:
            print(f"{name}: {error}", file=sys.stderr)
            return 1
        summaries.append(summary)
        print(f"{name}: {summary.killed}/{summary.killed} killed (100%), {summary.controls} controls, "
              f"{summary.seconds:.2f}s", flush=True)
    killed = sum(summary.killed for summary in summaries)
    controls = sum(summary.controls for summary in summaries)
    print(f"Total: {killed}/{killed} killed (100%), {controls} controls, {time.monotonic() - start:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
