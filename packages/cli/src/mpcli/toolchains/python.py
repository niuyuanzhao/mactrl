"""Managed CPython rolling via uv, exact package sync, import checks, and console-script links."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import hashlib
import importlib.metadata as importlib_metadata
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any
from urllib.parse import unquote, urlparse

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from mpcore.fs import remove_path_safe, write_file_locked
from mpcore.process import LSOF, parse_text_files, text_files_argv
from mpcore.paths import ASSETS_ENTRY_POINT_GROUP, assets_root, brew_prefix, package_assets_dir, stable_path
from mpcli.machine import MachineConfigError, MachineContext, machine_context, offline_requested, read_text_list
from mpcli.phases import PhaseResult
from mpcli.runner import CAPTURE_LIMIT_BYTES, Runner, checked_run, describe_failure, succeeded
from mpcli.toolchains import ToolchainError, ensure_formula, find_tool, replace_symlink

REQUIREMENTS_FILE = "python-requirements.txt"
OVERRIDES_FILE = "python-overrides.txt"
CHECKS_FILE = "python-import-checks.txt"
CONSOLE_MANIFEST = "python-console-scripts.txt"
ASSET_MANIFEST = "python-asset-links.txt"
DIRECT_URL_STATE = "python-direct-urls.json"
HOMEBREW_SRC_ENV = "MACTRL_HOMEBREW_SRC"
_FINGERPRINT_SKIP_DIRS = frozenset({
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
    "node_modules",
})
_SELF_MACTRL_PACKAGES: tuple[tuple[str, str, str], ...] = (
    ("mactrl-core", "yaml-roundtrip", "core"),
    ("mactrl-host", "", "host"),
    ("mactrl", "", "cli"),
)
_SELF_MACTRL_NAMES = frozenset(name for name, _, _ in _SELF_MACTRL_PACKAGES)
_PRERELEASE = re.compile(r"(?:[ab]|rc)\d|dev")
_STANDARD_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin",
                  "/usr/bin", "/bin", "/usr/sbin", "/sbin")
_DIST_SCRIPT = (
    "import importlib.metadata as m, json; "
    "print(json.dumps([{'name': (d.metadata.get('Name') or '').strip(), "
    "'requires': list(d.requires or ())} for d in m.distributions() if (d.metadata.get('Name') or '').strip()]))"
)
# Runs inside the target interpreter: `find_spec` on a top-level name locates the package without importing it.
_ASSETS_SCRIPT = (
    "import importlib.metadata as m, importlib.util as u, json, os\n"
    "found = {}\n"
    f"for ep in m.entry_points(group={ASSETS_ENTRY_POINT_GROUP!r}):\n"
    "    name = ep.value.strip()\n"
    "    spec = u.find_spec(name) if name.isidentifier() else None\n"
    "    locations = (spec and spec.submodule_search_locations) or ()\n"
    "    dirs = [os.path.join(p, 'assets') for p in locations]\n"
    "    found.setdefault(name, next((d for d in dirs if os.path.isdir(d)), dirs[0] if dirs else None))\n"
    "print(json.dumps(sorted(found.items())))\n"
)


def parse_stable_cpython(name: str) -> Version | None:
    """Extract a concrete major.minor.micro Version from `cpython-<ver>-...`; skip aliases, prereleases, `+` variants."""
    if not name.startswith("cpython-") or "+" in name:
        return None
    parts = name.split("-")
    if len(parts) < 2 or _PRERELEASE.search(parts[1]):
        return None
    try:
        version = Version(parts[1])
    except InvalidVersion:
        return None
    if version.is_prerelease or version.is_devrelease or len(version.release) < 3:
        return None
    return version


def downloadable_stable_versions(text: str) -> list[Version]:
    """Stable CPython versions from `uv python list --only-downloads --all-versions`."""
    versions = set()
    for line in text.splitlines():
        token = line.split(None, 1)[0] if line.strip() else ""
        parsed = parse_stable_cpython(token)
        if parsed is not None:
            versions.add(parsed)
    return sorted(versions)


def installed_stable_versions(uv_python_dir: Path) -> list[Version]:
    """Concrete stable CPython installations under uv's python directory (ignoring minor-series symlinks)."""
    if not uv_python_dir.is_dir():
        return []
    versions = set()
    for entry in uv_python_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        parsed = parse_stable_cpython(entry.name)
        if parsed is not None:
            versions.add(parsed)
    return sorted(versions)


def _uv_python_dir(ctx: MachineContext) -> Path:
    return ctx.local_share / "uv" / "python"


def _is_under(target: str, root: Path) -> bool:
    try:
        Path(target).relative_to(root)
        return True
    except ValueError:
        return False


def _resolved_symlink_target(dest: Path) -> Path:
    raw = os.readlink(dest)
    path = Path(raw)
    if not path.is_absolute():
        path = dest.parent / path
    return Path(os.path.normpath(str(path)))


def _normalize_retired_roots(retired_roots: Sequence[Path | str] | None) -> list[Path]:
    if not retired_roots:
        return []
    return [Path(os.path.normpath(str(Path(root).expanduser()))) for root in retired_roots]


def _is_retired_link(dest: Path, retired_roots: Sequence[Path]) -> bool:
    if not retired_roots or not dest.is_symlink():
        return False
    target = _resolved_symlink_target(dest)
    return any(_is_under(str(target), root) for root in retired_roots)


def _profile_retired_roots(profile: Any) -> list[Path]:
    raw_roots = getattr(profile, "console_script_retired_roots", None) or ()
    if not raw_roots:
        return []
    from mpcli.plugins import expand_placeholders

    return [
        Path(os.path.normpath(str(Path(expand_placeholders(str(root), profile)).expanduser())))
        for root in raw_roots
    ]


_INTERPRETER_LINK = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:-config)?$")


def _search_dirs_for(search_dirs: Sequence[Path] | None) -> list[Path]:
    if search_dirs is not None:
        return list(search_dirs)
    # Include standard system and Homebrew dirs so short launchd PATHs do not miss shadowing.
    return [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p] + [Path(p) for p in _STANDARD_DIRS]


def _is_shadowed(name: str, dirs: Sequence[Path], *, user_bin: Path, uv_root: Path,
                 retired_roots: Sequence[Path] = ()) -> bool:
    """True when another PATH dir provides `name`; dirs inside retired legacy roots never count."""
    for d in dirs:
        if d == user_bin or _is_under(str(d), uv_root):
            continue
        if any(_is_under(str(d), root) for root in retired_roots):
            continue
        if (d / name).exists():
            return True
    return False


def _plan_retired_takeovers(
    managed_bin: Path,
    user_bin: Path,
    *,
    uv_root: Path,
    retired_roots: Sequence[Path],
    search_dirs: Sequence[Path] | None = None,
) -> list[str]:
    if not retired_roots or not managed_bin.is_dir():
        return []
    dirs = _search_dirs_for(search_dirs)
    takeovers: list[str] = []
    for entry in sorted(managed_bin.iterdir()):
        if not entry.is_file() or not os.access(entry, os.X_OK):
            continue
        name = entry.name
        if _INTERPRETER_LINK.fullmatch(name):
            continue
        dest = user_bin / name
        if not _is_retired_link(dest, retired_roots):
            continue
        if _is_shadowed(name, dirs, user_bin=user_bin, uv_root=uv_root, retired_roots=retired_roots):
            continue
        takeovers.append(name)
    return takeovers


def _latest_installed_bin(uv_python_dir: Path) -> Path | None:
    if not uv_python_dir.is_dir():
        return None
    best: tuple[Version, Path] | None = None
    for entry in uv_python_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        parsed = parse_stable_cpython(entry.name)
        if parsed is None:
            continue
        candidate = entry / "bin"
        if candidate.is_dir() and (best is None or parsed > best[0]):
            best = (parsed, candidate)
    return best[1] if best is not None else None


def link_console_scripts(
    managed_bin: Path, user_bin: Path, manifest: Path, *, uv_root: Path | None = None,
    search_dirs: Sequence[Path] | None = None, dry_run: bool = False,
    retired_roots: Sequence[Path | str] | None = None,
) -> tuple[list[str], list[str]]:
    """Symlink console scripts not shadowed elsewhere on PATH into user_bin; prune stale links."""
    root = uv_root if uv_root is not None else managed_bin.parent.parent
    dirs = _search_dirs_for(search_dirs)
    normalized_retired = _normalize_retired_roots(retired_roots)
    previous = set(read_text_list(manifest, required=False))
    desired: dict[str, Path] = {}
    if managed_bin.is_dir():
        for entry in sorted(managed_bin.iterdir()):
            if not entry.is_file() or not os.access(entry, os.X_OK):
                continue
            name = entry.name
            # Never hijack interpreter symlinks (python, python3, python3.15, python3-config).
            if _INTERPRETER_LINK.fullmatch(name):
                continue
            dest = user_bin / name
            if dest.exists() or dest.is_symlink():
                # Re-point links we own under uv_root, or symlinks under declared retired roots;
                # leave regular files, interpreter links, and other foreign symlinks alone.
                owned_link = name in previous and dest.is_symlink() and _is_under(os.readlink(dest), root)
                retired_link = _is_retired_link(dest, normalized_retired)
                if not (owned_link or retired_link):
                    continue
            if _is_shadowed(name, dirs, user_bin=user_bin, uv_root=root, retired_roots=normalized_retired):
                continue
            desired[name] = entry

    def removable(name: str, dest: Path) -> bool:
        return not _INTERPRETER_LINK.fullmatch(name) and dest.is_symlink() and _is_under(os.readlink(dest), root)

    _, removed = _sync_link_farm(desired, user_bin, manifest, previous, removable=removable, dry_run=dry_run)
    return list(desired), removed


def _sync_link_farm(
    desired: Mapping[str, Path], link_dir: Path, manifest: Path, previous: Iterable[str], *,
    removable: Callable[[str, Path], bool], dry_run: bool,
) -> tuple[list[str], list[str]]:
    """Reconcile a manifest-owned symlink farm and return `(changed, removed)`.

    Atomically points `link_dir/<name>` at each desired target, unlinks previously owned names
    that are no longer desired when `removable(name, path)` accepts them, and records the desired
    names as the new manifest. A dry run reports the same plan without touching the filesystem.
    """
    changed: list[str] = []
    for name, target in desired.items():
        dest = link_dir / name
        if dry_run:
            if not (dest.is_symlink() and os.readlink(dest) == str(target)):
                changed.append(name)
        elif replace_symlink(target, dest):
            changed.append(name)
    removed: list[str] = []
    for name in sorted(set(previous) - set(desired)):
        dest = link_dir / name
        if removable(name, dest):
            if not dry_run:
                dest.unlink(missing_ok=True)
            removed.append(name)
    if not dry_run:
        write_file_locked(manifest, ("\n".join(desired) + ("\n" if desired else "")).encode("utf-8"))
    return changed, removed


def discover_package_assets(ctx: MachineContext, python: Path) -> dict[str, Path | None]:
    """Map each package declared under the `mactrl.assets` entry-point group to its `assets` dir.

    Runs one isolated (`-I`) subprocess of `python`, so the answer describes that interpreter's
    site-packages; packages are located with `find_spec`, never imported. A declared package that
    cannot be located maps to None. Raises ToolchainError when the probe fails or prints anything
    but the expected JSON list of `[package, directory-or-null]` pairs.
    """
    raw = _run_checked(ctx, [str(python), "-I", "-c", _ASSETS_SCRIPT], capture=True)
    try:
        listing = json.loads(raw)
    except ValueError as exc:
        raise ToolchainError(f"Asset discovery in {python} printed invalid JSON: {exc}") from exc
    if not isinstance(listing, list) or not all(
        isinstance(row, list) and len(row) == 2 and isinstance(row[0], str)
        and (row[1] is None or isinstance(row[1], str))
        for row in listing
    ):
        raise ToolchainError(f"Asset discovery in {python} printed an unexpected JSON shape.")
    return {name: Path(directory) if directory else None for name, directory in listing}


def link_package_assets(
    assets: Mapping[str, Path | None], root: Path, manifest: Path, *, dry_run: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """Point `<root>/<package>` at the stable spelling of each existing package asset directory.

    Links the manifest owned but that are no longer declared (or whose package lost its asset
    directory) are removed; anything at a link path that is not a symlink is never replaced or
    deleted. Returns `(changed, removed, problems)`: names created or re-pointed, names unlinked,
    and human-readable reasons for declared packages that were skipped.
    """
    previous = read_text_list(manifest, required=False)
    desired: dict[str, Path] = {}
    problems: list[str] = []
    for name, directory in sorted(assets.items()):
        try:
            dest = package_assets_dir(name, explicit=root)
        except ValueError as exc:
            problems.append(f"skipped asset package {name!r}: {exc}")
            continue
        if directory is None or not directory.is_dir():
            problems.append(f"skipped asset package {name}: no assets directory in the target interpreter")
            continue
        if dest.exists() and not dest.is_symlink():
            problems.append(f"left {dest} unchanged: it is not a symlink")
            continue
        desired[name] = stable_path(directory)
    changed, removed = _sync_link_farm(
        desired, root, manifest, previous, removable=lambda _name, dest: dest.is_symlink(), dry_run=dry_run,
    )
    return changed, removed, problems


def _resolve_python_files(
    ctx: MachineContext,
    plugin_reqs: Sequence[str],
) -> tuple[Path | None, Path | None, Path | None]:
    """Locate python-*.txt files; preserve strict overrides/checks guard whenever python-requirements.txt exists."""
    if ctx.packages_dir is None:
        return None, None, None
    req_file = ctx.package_file(REQUIREMENTS_FILE)
    overrides_file = ctx.package_file(OVERRIDES_FILE)
    checks_file = ctx.package_file(CHECKS_FILE)
    if req_file.is_file():
        for path in (overrides_file, checks_file):
            if not path.is_file():
                # Never fall back to an empty overrides or checks file next to python-requirements.txt.
                raise MachineConfigError(f"Required Python declaration file is missing: {path}")
        return req_file, overrides_file, checks_file
    if not plugin_reqs:
        return None, None, None
    return (
        None,
        overrides_file if overrides_file.is_file() else None,
        checks_file if checks_file.is_file() else None,
    )


def _direct_url_specs(lines: Sequence[str]) -> list[tuple[str, str]]:
    """Canonical `(name, url)` pairs of PEP 508 requirements using a direct URL (file://, git+, http(s)://)."""
    specs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in lines:
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("-"):
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            continue
        if req.url:
            canon = canonicalize_name(req.name)
            if canon not in seen:
                seen.add(canon)
                specs.append((canon, req.url))
    return specs


def _direct_url_packages(lines: Sequence[str]) -> list[str]:
    """Canonical names of PEP 508 requirements using a direct URL (file://, git+, http(s)://)."""
    return [name for name, _ in _direct_url_specs(lines)]


def _fingerprint_direct_url(url: str) -> str | None:
    """Content SHA-256 of a local `file://` package directory/archive, or None for remote/missing URLs."""
    pkg_path = _file_url_to_path(url)
    if pkg_path is None:
        return None
    try:
        if pkg_path.is_file():
            digest = hashlib.sha256()
            digest.update(url.encode("utf-8", "surrogateescape") + b"\0file\0")
            with pkg_path.open("rb") as fh:
                while chunk := fh.read(65536):
                    digest.update(chunk)
            return digest.hexdigest()
        if not pkg_path.is_dir():
            return None
        digest = hashlib.sha256()
        digest.update(url.encode("utf-8", "surrogateescape") + b"\0dir\0")
        for dirpath, dirnames, filenames in os.walk(pkg_path):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _FINGERPRINT_SKIP_DIRS and not d.endswith(".egg-info")
            )
            for fn in sorted(filenames):
                if fn.endswith((".pyc", ".pyo")):
                    continue
                fp = os.path.join(dirpath, fn)
                if os.path.islink(fp):
                    continue
                rel = os.path.relpath(fp, pkg_path)
                digest.update(rel.encode("utf-8", "surrogateescape") + b"\0")
                with open(fp, "rb") as fh:
                    while chunk := fh.read(65536):
                        digest.update(chunk)
                digest.update(b"\0")
        return digest.hexdigest()
    except OSError:
        return None


def _load_direct_url_state(state_file: Path) -> tuple[str | None, dict[str, str]]:
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {}
    if not isinstance(raw, dict):
        return None, {}
    python_path = raw.get("python") if isinstance(raw.get("python"), str) else None
    pkgs_raw = raw.get("packages")
    if not isinstance(pkgs_raw, dict):
        return python_path, {}
    return python_path, {str(k): str(v) for k, v in pkgs_raw.items() if isinstance(k, str) and isinstance(v, str)}


def _stale_direct_url_packages(
    specs: Sequence[tuple[str, str]],
    *,
    target_python: Path,
    state_file: Path,
) -> tuple[list[str], dict[str, str]]:
    """Return `(stale_names, current_fingerprints)` so unchanged local `file://` packages are not rebuilt."""
    if not specs:
        return [], {}
    recorded_py, recorded_pkgs = _load_direct_url_state(state_file)
    same_interpreter = recorded_py == str(target_python)
    prev = recorded_pkgs if same_interpreter else {}
    stale: list[str] = []
    current: dict[str, str] = {}
    for name, url in specs:
        fp = _fingerprint_direct_url(url)
        if fp is None:
            stale.append(name)
            continue
        current[name] = fp
        if prev.get(name) != fp:
            stale.append(name)
    return stale, current


def _save_direct_url_state(state_file: Path, target_python: Path, fingerprints: Mapping[str, str]) -> None:
    payload = {"python": str(target_python), "packages": dict(sorted(fingerprints.items()))}
    write_file_locked(state_file, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _run_checked(ctx: MachineContext, argv: Sequence[str], *, capture: bool = False,
                 env: dict[str, str] | None = None) -> bytes:
    return checked_run(ctx.runner, argv, env=env, capture=capture, error_cls=ToolchainError).stdout


def import_checks(checks_file: Path) -> list[str]:
    """Check statements: every non-blank line not starting with `#` (inline `#` is kept)."""
    from mpcore.fs import ensure_local

    ensure_local(checks_file)
    lines = checks_file.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.strip() and not line.startswith("#")]


def _check_imports(ctx: MachineContext, python: Path, checks: Sequence[str]) -> list[str]:
    failures: list[str] = []
    for line in checks:
        result = ctx.runner([str(python), "-c", line], capture=True, timeout=60)
        if not succeeded(result):
            tail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()[-3:]
            detail = " | ".join(tail)
            failures.append(f"{line} ({detail})" if detail else line)
    return failures


def _plugin_python_requires(
    profile: Any,
    *,
    require_cached: bool = False,
    resolved: Any | None = None,
) -> tuple[list[str], list[str], list[str], Any | None]:
    if profile is None:
        return [], [], [], None
    from mpcli.plugins import resolve_profile_plugins

    resolved_plugins = resolved if resolved is not None else resolve_profile_plugins(profile)
    if require_cached:
        uncached = [item.name for item in resolved_plugins.plugins if item.status == "uncached"]
        if uncached:
            raise ToolchainError(
                f"Active plugin(s) are not cached yet ({', '.join(uncached)}); "
                "run `mactrl sync --only plugins-fetch` (or `mactrl plugin update`) first so "
                "Python exact-sync cannot strip plugin-owned packages."
            )
    req = resolved_plugins.requires
    return list(req.python), list(req.python_overrides), list(req.python_checks), resolved_plugins


def _has_mactrl_core_packages(root: Path) -> bool:
    return all(
        (root / "packages" / subdir / "pyproject.toml").is_file()
        for _, _, subdir in _SELF_MACTRL_PACKAGES
    )


def _file_url_to_path(url: str) -> Path | None:
    if not url.startswith("file://"):
        return None
    parsed = urlparse(url)
    raw_path = unquote(parsed.path)
    return Path(raw_path) if raw_path else None


def _root_from_direct_url_metadata() -> Path | None:
    for dist_name, _, subdir in reversed(_SELF_MACTRL_PACKAGES):
        try:
            raw = importlib_metadata.distribution(dist_name).read_text("direct_url.json")
        except (importlib_metadata.PackageNotFoundError, OSError):
            continue
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        url = str(data.get("url") or "").strip() if isinstance(data, dict) else ""
        pkg_path = _file_url_to_path(url)
        if pkg_path is None:
            continue
        try:
            resolved = pkg_path.resolve()
        except OSError:
            continue
        if resolved.name == subdir and resolved.parent.name == "packages":
            candidate = resolved.parent.parent
            if _has_mactrl_core_packages(candidate):
                return candidate
    return None


def resolve_self_mactrl_root(
    profile: Any = None,
    *,
    existing_reqs: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve the monorepo or Homebrew-staged source root containing `packages/{core,host,cli}`.

    Ensures `sync-python` exact-sync always keeps `mactrl`, `mactrl-host`, and
    `mactrl-core[yaml-roundtrip]` installed and upgraded inside the single rolling `uv` Python
    (zero venvs).
    """
    from mpcli.plugins import resolve_source_dir

    source_env = os.environ if env is None else env

    # 1. Reuse any monorepo root already referenced by plugin/user direct file:// URLs to avoid conflicts.
    for raw in existing_reqs:
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("-"):
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            continue
        if canonicalize_name(req.name) not in _SELF_MACTRL_NAMES or not req.url:
            continue
        pkg_path = _file_url_to_path(req.url)
        if pkg_path is None:
            continue
        try:
            resolved = pkg_path.resolve()
        except OSError:
            continue
        if resolved.parent.name == "packages":
            candidate = resolved.parent.parent
            if _has_mactrl_core_packages(candidate):
                return candidate

    # 2. Cached/configured single-monorepo checkout (e.g. `<cache_dir>/plugins/niuyuanzhao__mactrl`).
    src_dir = resolve_source_dir(profile, env=source_env)
    if src_dir is not None and _has_mactrl_core_packages(src_dir):
        return src_dir.resolve()

    # 3. Staged source tree exported by Homebrew's `/opt/homebrew/bin/mactrl` launcher.
    raw_hb_src = (source_env.get(HOMEBREW_SRC_ENV) or "").strip()
    if raw_hb_src:
        hb_candidate = Path(raw_hb_src).expanduser()
        if _has_mactrl_core_packages(hb_candidate):
            return hb_candidate.resolve()

    # 4. Default Homebrew formula staged source tree (`<brew_prefix>/opt/mactrl/libexec/src`).
    hb_candidates: list[Path] = [brew_prefix(env=source_env) / "opt" / "mactrl" / "libexec" / "src"]
    for fallback_prefix in ("/opt/homebrew", "/usr/local"):
        path = Path(fallback_prefix) / "opt" / "mactrl" / "libexec" / "src"
        if path not in hb_candidates:
            hb_candidates.append(path)
    for candidate in hb_candidates:
        if _has_mactrl_core_packages(candidate):
            return candidate.resolve()

    # 5. Installed direct_url.json metadata when running from site-packages without env hints.
    meta_root = _root_from_direct_url_metadata()
    if meta_root is not None:
        return meta_root

    # 6. Running directly from a local monorepo checkout.
    try:
        dev_root = Path(__file__).resolve().parents[4]
        if _has_mactrl_core_packages(dev_root):
            return dev_root
    except IndexError:
        pass
    return None


def self_mactrl_requirements(
    profile: Any = None,
    *,
    existing_reqs: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return PEP 508 requirements keeping `mactrl-core[yaml-roundtrip]`, `mactrl-host`, and `mactrl` synced."""
    existing_urls: dict[str, str] = {}
    for raw in existing_reqs:
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("-"):
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            continue
        if req.url:
            existing_urls[canonicalize_name(req.name)] = req.url

    root = resolve_self_mactrl_root(profile, existing_reqs=existing_reqs, env=env)
    if root is None:
        return []

    reqs: list[str] = []
    for dist_name, extra, subdir in _SELF_MACTRL_PACKAGES:
        pkg_dir = (root / "packages" / subdir).resolve()
        target_url = f"file://{pkg_dir}"
        extra_part = f"[{extra}]" if extra else ""
        prior_url = existing_urls.get(dist_name)
        if prior_url is not None and prior_url != target_url:
            if extra_part:
                reqs.append(f"{dist_name}{extra_part}")
            continue
        reqs.append(f"{dist_name}{extra_part} @ {target_url}")
    return reqs


def _active_python_version(local_bin: Path, uv_python_dir: Path) -> Version | None:
    """Version of CPython currently targeted by `~/.local/bin/python3` inside uv's python dir, or None."""
    link = local_bin / "python3"
    if not link.is_symlink():
        return None
    target = _resolved_symlink_target(link)
    try:
        rel = target.relative_to(uv_python_dir)
    except ValueError:
        try:
            rel = Path(os.path.realpath(target)).relative_to(Path(os.path.realpath(uv_python_dir)))
        except (OSError, ValueError):
            return None
    return parse_stable_cpython(rel.parts[0]) if rel.parts else None


def _versions_referenced(texts: Iterable[str], roots: Iterable[str]) -> set[Version]:
    """Stable CPython versions named by any `<root>/cpython-<ver>-...` occurrence in texts."""
    prefixes = {root.rstrip("/") + "/" for root in roots}
    found: set[Version] = set()
    for text in texts:
        for prefix in prefixes:
            idx = text.find(prefix)
            while idx != -1:
                head = (text[idx + len(prefix):].split("/", 1)[0].split() or [""])[0]
                parsed = parse_stable_cpython(head)
                if parsed is not None:
                    found.add(parsed)
                idx = text.find(prefix, idx + len(prefix))
    return found


def _live_python_versions(ctx: MachineContext, uv_python_dir: Path) -> set[Version]:
    """Stable CPython versions under uv_python_dir still in use by this or any live user process.

    A version is in use when this interpreter runs from it, when a command line names it
    (`ps`), or when a process maps a file from it as executable text (`lsof -d txt`: the
    interpreter image and loaded extension modules). The `lsof` view catches processes started
    through the stable `~/.local/bin/python3` link, whose command line hides the versioned
    interpreter. Raises ToolchainError when either listing is unavailable or `lsof` does not
    list this process, so callers keep every version instead of acting on an unknown answer.
    """
    roots = {str(uv_python_dir), os.path.realpath(uv_python_dir)}
    texts = [os.path.realpath(path) for path in (sys.executable, sys.prefix) if path]
    ps = ctx.runner(["/bin/ps", "-xo", "command="], capture=True, timeout=15)
    if not succeeded(ps):
        raise ToolchainError(describe_failure(ps))
    texts += ps.stdout.decode("utf-8", errors="replace").splitlines()
    lsof = ctx.runner(text_files_argv(uid=os.getuid()), capture=True, timeout=30)
    if not succeeded(lsof):
        raise ToolchainError(describe_failure(lsof))
    if len(lsof.stdout) >= CAPTURE_LIMIT_BYTES:
        raise ToolchainError("`lsof -d txt` output reached the capture limit; its view of user processes is incomplete")
    files = parse_text_files(lsof.stdout)
    if os.getpid() not in files:
        raise ToolchainError("`lsof -d txt` did not list this process; its view of user processes is incomplete")
    texts += [path for entries in files.values() for path, _inode in entries]
    return _versions_referenced(texts, roots)


def _has_pending_python_prune(profile: Any, *, resolved: Any | None = None) -> bool:
    from mpcli.plugins import load_ownership_ledger, resolve_profile_plugins

    raw = getattr(profile, "state_dir", None)
    if not raw:
        return False
    ledger = load_ownership_ledger(Path(str(raw)).expanduser())
    plugins_map = ledger.get("plugins") or {}
    if not plugins_map:
        return False
    try:
        resolved_plugins = resolved if resolved is not None else resolve_profile_plugins(profile)
        active_names = {p.name for p in resolved_plugins.plugins if p.active}
    except (OSError, ValueError):
        active_names = set()
    for key, entry in plugins_map.items():
        if isinstance(entry, dict) and entry.get("python") and (entry.get("pending_prune") or key not in active_names):
            return True
    return False


def _stage_readonly_file_reqs(reqs: Sequence[str], staging_dir: Path) -> list[str]:
    """Copy read-only local `file://` package dirs into `staging_dir` so setuptools egg_info never hits EACCES."""
    staged: list[str] = []
    copied: dict[Path, Path] = {}
    for raw in reqs:
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("-"):
            staged.append(raw)
            continue
        try:
            req = Requirement(cleaned)
        except InvalidRequirement:
            staged.append(raw)
            continue
        if not req.url or not req.url.startswith("file://"):
            staged.append(raw)
            continue
        pkg_path = _file_url_to_path(req.url)
        if pkg_path is None or not pkg_path.is_dir():
            staged.append(raw)
            continue
        src_dir = pkg_path / "src"
        is_readonly = (not os.access(pkg_path, os.W_OK)) or (src_dir.is_dir() and not os.access(src_dir, os.W_OK))
        if not is_readonly:
            staged.append(raw)
            continue
        resolved = pkg_path.resolve()
        dest = copied.get(resolved)
        if dest is None:
            dest = staging_dir / "_ro_src" / f"{len(copied)}_{resolved.name}"
            shutil.copytree(resolved, dest)
            for root_dir, dirnames, filenames in os.walk(dest):
                os.chmod(root_dir, os.stat(root_dir).st_mode | 0o700)
                for fn in filenames:
                    fp = os.path.join(root_dir, fn)
                    if not os.path.islink(fp):
                        os.chmod(fp, os.stat(fp).st_mode | 0o600)
            copied[resolved] = dest
        extras_part = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
        marker_part = f" ; {req.marker}" if req.marker is not None else ""
        staged.append(f"{canonicalize_name(req.name)}{extras_part} @ file://{dest}{marker_part}")
    return staged


def _pip_cache_dirs(home: Path) -> tuple[Path, ...]:
    default = home / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    xdg = Path(os.environ.get("XDG_CACHE_HOME", ""))
    roots = (default, xdg) if sys.platform == "darwin" and xdg.is_absolute() else (
        xdg if xdg.is_absolute() else default,
    )
    return tuple(dict.fromkeys(root / "pip" for root in roots))


def _clean_pip_cache(home: Path, actions: list[str], warnings: list[str], *, dry_run: bool) -> None:
    for cache in _pip_cache_dirs(home):
        try:
            # Do not follow redirected cache directories or arbitrary PIP_CACHE_DIR overrides.
            expected = home.resolve() / cache.relative_to(home) if cache.is_relative_to(home) else cache
            resolved = cache.resolve()
            package_dirs = {part.casefold() for part in resolved.parts}
            if resolved != expected or {"site-packages", "dist-packages"} & package_dirs:
                warnings.append(f"could not clean pip cache: unsafe cache path {cache}")
                continue
            cleaned = False
            for name in ("http-v2", "http", "wheels", "selfcheck"):
                # Limit removal to pip-owned cache entries, not the entire configured cache root.
                entry = cache / name
                try:
                    if not entry.is_symlink() and entry.is_dir():
                        cleaned |= dry_run or remove_path_safe(entry)
                except OSError as exc:
                    warnings.append(f"could not clean pip cache in {entry}: {exc}")
            if cleaned:
                actions.append(f"{'clean' if dry_run else 'cleaned'} pip cache in {cache}")
        except (OSError, RuntimeError) as exc:
            warnings.append(f"could not clean pip cache in {cache}: {exc}")


def run_phase(
    profile: Any,
    *,
    dry_run: bool,
    runner: Runner | None = None,
    offline: bool | None = None,
    prune_cache: bool = True,
) -> PhaseResult:
    """Roll and verify CPython, switch links, prune unused versions, and clean uv and pip caches online."""
    from mpcli.plugins import (
        clear_pending_pruned_ownership,
        merge_python_checks,
        merge_python_overrides,
        merge_python_requirements,
        resolve_profile_plugins,
    )

    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    offline_mode = offline_requested(profile, offline)
    actions: list[str] = []
    warnings: list[str] = []
    try:
        plugin_reqs, plugin_overrides, plugin_checks, resolved_plugins = _plugin_python_requires(
            profile, require_cached=True
        )
        req_file, overrides_file, checks_file = _resolve_python_files(ctx, plugin_reqs)
        pending_prune = _has_pending_python_prune(profile, resolved=resolved_plugins)
        if req_file is None and not plugin_reqs and not pending_prune:
            return PhaseResult(name="python", status="skipped", message="No Python requirements declared.")
        user_reqs = read_text_list(req_file, required=True) if req_file is not None else []
        user_overrides = read_text_list(overrides_file, required=True) if overrides_file is not None else []
        user_checks = import_checks(checks_file) if checks_file is not None else []
        effective_checks = merge_python_checks(user_checks, plugin_checks)
        self_reqs = self_mactrl_requirements(profile, existing_reqs=(*user_reqs, *plugin_reqs))
        extra_reqs = [*plugin_reqs, *self_reqs]
        effective_reqs = merge_python_requirements(user_reqs, extra_reqs) if (extra_reqs or req_file is None) else user_reqs
        merged_reqs = effective_reqs if (extra_reqs or req_file is None) else None
        merged_overrides = (
            merge_python_overrides(user_overrides, plugin_overrides)
            if (plugin_overrides or overrides_file is None)
            else None
        )
        direct_specs = _direct_url_specs(effective_reqs)
        uv = ensure_formula(profile, ctx, "uv", "uv")
        uv_python_dir = _uv_python_dir(ctx)
        installed = installed_stable_versions(uv_python_dir)
        if offline_mode:
            if not installed:
                raise ToolchainError("Offline mode requested but no managed CPython version is installed.")
            latest = installed[-1]
            warnings.append(f"offline mode: using installed CPython {latest} without querying remote downloads")
        else:
            raw_list = _run_checked(ctx, [uv, "python", "list", "--only-downloads", "--all-versions"], capture=True)
            downloadable = downloadable_stable_versions(raw_list.decode("utf-8", errors="replace"))
            if not downloadable:
                raise ToolchainError("uv returned no downloadable stable CPython versions.")
            latest = downloadable[-1]
            if installed and installed[-1] > latest:
                raise ToolchainError(
                    f"Downgrade refused: uv's latest downloadable CPython is {latest}, "
                    f"but {installed[-1]} is already installed.")
        version = str(latest)
        previous_active = _active_python_version(ctx.local_bin, uv_python_dir)
        switching_version = previous_active is not None and previous_active != latest
        req_label = req_file.name if req_file is not None else "plugins"
        ov_label = overrides_file.name if overrides_file is not None else "plugin-overrides"
        plugin_note = f" + {len(plugin_reqs)} plugin req(s)" if (req_file is not None and plugin_reqs) else ""
        links_root = assets_root(home=ctx.home)
        if not offline_mode:
            actions.append(f"uv python install {version}")
        actions += [
            f"uv pip compile {req_label}{plugin_note} with {ov_label} and exact-sync",
            f"run {len(effective_checks)} import check(s)",
            f"link ~/.local/bin/python{{,3}} to {version}",
            f"link package asset dirs ({ASSETS_ENTRY_POINT_GROUP}) under {links_root}",
        ]
        old_versions = [v for v in installed if v < latest]
        deferred_old = {previous_active} if switching_version and previous_active is not None else set()
        for old_v in old_versions:
            if old_v in deferred_old:
                actions.append(f"defer uv python uninstall {old_v} (until after restart-stale)")
            else:
                actions.append(f"uv python uninstall {old_v}")
        retired_roots = _profile_retired_roots(profile)
        clean_cache = prune_cache and not offline_mode
        if dry_run:
            existing_bin = _latest_installed_bin(uv_python_dir)
            if existing_bin is not None and retired_roots:
                planned_takeovers = _plan_retired_takeovers(
                    existing_bin,
                    ctx.local_bin,
                    uv_root=uv_python_dir,
                    retired_roots=retired_roots,
                )
                actions += [f"relink {name} (retired legacy link)" for name in planned_takeovers]
            if clean_cache:
                actions.append("clean uv cache")
                _clean_pip_cache(ctx.home, actions, warnings, dry_run=True)
            return PhaseResult(name="python", status="changed", actions=tuple(actions), warnings=tuple(warnings))
        if not offline_mode:
            # Install the versioned interpreter without flipping ~/.local/bin/python{,3} before checks pass.
            install_argv = [uv, "python", "install", "--quiet", version] if latest in installed else [uv, "python", "install", version]
            _run_checked(ctx, install_argv)
        found = _run_checked(ctx, [uv, "python", "find", version], capture=True).decode("utf-8", errors="replace").strip()
        target = Path(found.splitlines()[-1]) if found else Path("")
        if not found:
            raise ToolchainError(f"uv python find {version} returned an empty path.")
        direct_state_file = ctx.state_dir / DIRECT_URL_STATE
        stale_direct_pkgs, current_direct_fps = _stale_direct_url_packages(
            direct_specs, target_python=target, state_file=direct_state_file
        )
        ctx.cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ctx.cache_dir) as staging:
            staging_dir = Path(staging)
            compile_req = req_file
            if merged_reqs is not None or compile_req is None:
                staged_reqs = _stage_readonly_file_reqs(merged_reqs or (), staging_dir)
                compile_req = staging_dir / "effective-requirements.txt"
                write_file_locked(compile_req, ("\n".join(staged_reqs) + "\n").encode("utf-8"))
            compile_overrides = overrides_file
            if merged_overrides is not None or compile_overrides is None:
                compile_overrides = staging_dir / "effective-overrides.txt"
                content = "\n".join(merged_overrides or ()) + ("\n" if merged_overrides else "")
                write_file_locked(compile_overrides, content.encode("utf-8"))
            lock = staging_dir / "lock.txt"
            compile_argv = [
                uv, "pip", "compile", str(compile_req), "--python", str(target),
                "--overrides", str(compile_overrides), "-o", str(lock), "--quiet",
            ]
            if offline_mode:
                compile_argv.append("--offline")
            else:
                for pkg in stale_direct_pkgs:
                    compile_argv.extend(["--refresh-package", pkg])
            _run_checked(ctx, compile_argv)
            sync_argv = [uv, "pip", "sync", "--python", str(target), "--break-system-packages"]
            if offline_mode:
                sync_argv.append("--offline")
            else:
                for pkg in stale_direct_pkgs:
                    sync_argv.extend(["--reinstall-package", pkg])
            sync_argv.append(str(lock))
            _run_checked(ctx, sync_argv)
        failed_checks = _check_imports(ctx, target, effective_checks)
        if failed_checks:
            raise ToolchainError(
                "Import checks failed after sync (a package may have been silently downgraded): "
                + "; ".join(failed_checks))
        if current_direct_fps:
            _save_direct_url_state(direct_state_file, target, current_direct_fps)
        # Atomically switch ~/.local/bin/python{,3} ONLY after compile, sync, and import checks all pass.
        replace_symlink(target, ctx.local_bin / "python")
        replace_symlink(target, ctx.local_bin / "python3")
        takeovers = _plan_retired_takeovers(
            target.parent,
            ctx.local_bin,
            uv_root=uv_python_dir,
            retired_roots=retired_roots,
        )
        linked, removed = link_console_scripts(
            target.parent,
            ctx.local_bin,
            ctx.state_dir / CONSOLE_MANIFEST,
            uv_root=uv_python_dir,
            retired_roots=retired_roots,
        )
        actions += [f"relink {name} (retired legacy link)" for name in takeovers]
        actions.append(f"linked {len(linked)} console script(s)" + (f", removed {len(removed)}" if removed else ""))
        # Consumers may still record paths inside an older interpreter until its asset links are re-pointed,
        # so an unknown asset state or live-process view keeps every older version for this run.
        hold_reason: str | None = None
        try:
            declared_assets = discover_package_assets(ctx, target)
        except ToolchainError as exc:
            hold_reason = f"package asset discovery failed ({exc})"
            warnings.append(f"{hold_reason}; asset links left unchanged")
        else:
            changed_assets, pruned_assets, asset_problems = link_package_assets(
                declared_assets, links_root, ctx.state_dir / ASSET_MANIFEST,
            )
            actions.append(
                f"updated {len(changed_assets)} package asset link(s)"
                + (f", removed {len(pruned_assets)}" if pruned_assets else "")
            )
            warnings += asset_problems
        # Never uninstall the version switched away from in this sync (before restart-stale) or any version
        # still referenced by a live process (tmux, MCP servers, LaunchAgents).
        if old_versions:
            live_versions: set[Version] = set()
            if hold_reason is None:
                try:
                    live_versions = _live_python_versions(ctx, uv_python_dir)
                except ToolchainError as exc:
                    hold_reason = f"live-process scan failed ({exc})"
            for old_v in old_versions:
                if old_v in deferred_old:
                    warnings.append(
                        f"deferred uninstall of previous CPython {old_v} until after restart-stale completes"
                    )
                    continue
                if hold_reason is not None:
                    warnings.append(f"kept CPython {old_v}: {hold_reason}")
                    continue
                if old_v in live_versions:
                    warnings.append(f"kept CPython {old_v}: still referenced by live process(es)")
                    continue
                _run_checked(ctx, [uv, "python", "uninstall", str(old_v)])
        if pending_prune and getattr(profile, "state_dir", None):
            active_names = (
                [p.name for p in resolved_plugins.plugins if p.active]
                if resolved_plugins is not None
                else [p.name for p in resolve_profile_plugins(profile).plugins if p.active]
            )
            clear_pending_pruned_ownership(Path(str(profile.state_dir)).expanduser(), "python", active_plugins=active_names)
        if clean_cache:
            # Prune only drops dangling entries; clean also drops cached wheels for old package versions.
            try:
                _run_checked(ctx, [uv, "cache", "clean", "--quiet"], capture=True)
            except (ToolchainError, OSError) as exc:
                warnings.append(f"could not clean uv cache: {exc}")
            else:
                actions.append("cleaned uv cache")
            _clean_pip_cache(ctx.home, actions, warnings, dry_run=False)
    except (MachineConfigError, ToolchainError, OSError, ValueError) as exc:
        return PhaseResult(
            name="python", status="failed", message=str(exc),
            actions=tuple(actions), warnings=tuple(warnings), exit_code=1,
        )
    return PhaseResult(
        name="python", status="changed", actions=tuple(actions),
        warnings=tuple(warnings), message=f"Python {version} synced.",
    )


def _requirement_name(line: str) -> str | None:
    if line.startswith("-"):
        return None
    try:
        return canonicalize_name(Requirement(line).name)
    except InvalidRequirement:
        head = re.split(r"[\s\[<>=!~;]", line, maxsplit=1)[0]
        return canonicalize_name(head) if head else None


def _names_from_requirements(lines: Iterable[str]) -> set[str]:
    names = set()
    for line in lines:
        name = _requirement_name(line)
        if name:
            names.add(name)
    return names


def _installed_distributions(ctx: MachineContext) -> list[dict[str, Any]]:
    user_python = ctx.local_bin / "python3"
    python = str(user_python) if os.access(user_python, os.X_OK) else find_tool(ctx, "python3")
    if python is None:
        return []
    result = ctx.runner([python, "-c", _DIST_SCRIPT], capture=True, timeout=60)
    if not succeeded(result):
        return []
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _metadata_closure(selected: set[str], distributions: list[dict[str, Any]]) -> set[str]:
    by_name = {canonicalize_name(item["name"]): item for item in distributions if item.get("name")}
    visited: set[str] = set()
    stack = list(selected)
    while stack:
        current = stack.pop()
        if current in visited or current not in by_name:
            continue
        visited.add(current)
        for raw in by_name[current].get("requires") or ():
            try:
                req = Requirement(raw)
                if req.marker is not None and not req.marker.evaluate():
                    continue
                dep = canonicalize_name(req.name)
            except InvalidRequirement:
                dep = _requirement_name(raw)
            if dep and dep not in visited:
                stack.append(dep)
    return visited


def python_inventory(
    ctx: MachineContext,
    *,
    profile: Any = None,
    resolved: Any | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Return `(selected, installed, keep_closure)` normalized to PEP 503 names (read-only)."""
    from mpcli.plugins import merge_python_overrides, merge_python_requirements

    req_file = ctx.package_file(REQUIREMENTS_FILE) if ctx.packages_dir else None
    overrides = ctx.package_file(OVERRIDES_FILE) if ctx.packages_dir else None
    user_req_lines = read_text_list(req_file, required=False) if req_file else []
    user_ov_lines = read_text_list(overrides, required=False) if overrides else []
    plugin_reqs, plugin_overrides, _, _ = _plugin_python_requires(profile, resolved=resolved)
    effective_req_lines = merge_python_requirements(user_req_lines, plugin_reqs) if plugin_reqs else user_req_lines
    effective_ov_lines = merge_python_overrides(user_ov_lines, plugin_overrides) if plugin_overrides else user_ov_lines
    selected = _names_from_requirements(effective_req_lines)
    self_reqs = (
        self_mactrl_requirements(profile, existing_reqs=effective_req_lines)
        if (profile is not None and (user_req_lines or plugin_reqs))
        else []
    )
    compile_req_lines = merge_python_requirements(effective_req_lines, self_reqs) if self_reqs else effective_req_lines
    distributions = _installed_distributions(ctx)
    installed = {canonicalize_name(item["name"]) for item in distributions if item.get("name")}
    uv = find_tool(ctx, "uv")
    user_python = ctx.local_bin / "python3"
    python_bin = str(user_python) if os.access(user_python, os.X_OK) else find_tool(ctx, "python3")
    can_compile = bool(
        uv
        and ((req_file and req_file.is_file()) or plugin_reqs)
        and ((overrides and overrides.is_file()) or plugin_overrides or bool(self_reqs))
    )
    if can_compile and uv:
        with tempfile.TemporaryDirectory() as staging:
            staging_dir = Path(staging)
            compile_req = req_file
            if plugin_reqs or self_reqs or compile_req is None or not compile_req.is_file():
                staged_inv_reqs = _stage_readonly_file_reqs(compile_req_lines, staging_dir)
                compile_req = staging_dir / "effective-requirements.txt"
                compile_req.write_text("\n".join(staged_inv_reqs) + "\n", encoding="utf-8")
            compile_ov = overrides
            if plugin_overrides or compile_ov is None or not compile_ov.is_file():
                compile_ov = staging_dir / "effective-overrides.txt"
                compile_ov.write_text("\n".join(effective_ov_lines) + ("\n" if effective_ov_lines else ""), encoding="utf-8")
            lock = staging_dir / "lock.txt"
            compile_argv = [uv, "pip", "compile", str(compile_req), "--overrides", str(compile_ov), "-o", str(lock),
                            "--quiet"]
            if python_bin:
                compile_argv.extend(["--python", python_bin])
            # Read-only inventory must never download a CPython interpreter.
            compiled = ctx.runner(compile_argv, env={"UV_PYTHON_DOWNLOADS": "never"}, capture=True, timeout=180)
            if succeeded(compiled) and lock.is_file():
                closure = _names_from_requirements(read_text_list(lock, required=False))
                return selected, installed, closure
    return selected, installed, _metadata_closure(selected | _names_from_requirements(self_reqs), distributions)
