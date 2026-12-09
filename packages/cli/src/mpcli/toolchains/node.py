"""Node LTS via fnm under ~/.local/share/node and npm globals in the user npm prefix."""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
from typing import Any

from packaging.version import InvalidVersion, Version

from mpcli.machine import MachineContext, machine_context
from mpcli.manifest import active_packages
from mpcli.phases import PhaseResult
from mpcli.runner import Runner, describe_failure, succeeded
from mpcli.toolchains import ToolchainError, ensure_formula, replace_symlink

_VERSION = re.compile(r"v\d+(?:\.\d+)*")


def _env(ctx: MachineContext) -> dict[str, str]:
    path = os.pathsep.join([str(ctx.local_bin), str(ctx.npm_prefix / "bin"), os.environ.get("PATH", "")])
    return {"FNM_DIR": str(ctx.node_root), "PATH": path}


def _sort_key(tag: str) -> tuple[int, Version]:
    try:
        return 0, Version(tag.lstrip("v"))
    except InvalidVersion:
        return -1, Version("0")


def parse_fnm_list(text: str) -> tuple[str | None, list[str]]:
    """Return the `lts-latest` version (or highest installed) and all installed versions."""
    lts = None
    versions: set[str] = set()
    for line in text.splitlines():
        found = _VERSION.findall(line)
        versions.update(found)
        if "lts-latest" in line and found and lts is None:
            lts = found[0]
    ordered = sorted(versions, key=_sort_key)
    return lts or (ordered[-1] if ordered else None), ordered


def parse_npm_outdated(text: str) -> list[tuple[str, str, str]]:
    """Parse `npm outdated -g --parseable` lines into `(package, current, latest)`."""
    rows = []
    for line in text.splitlines():
        fields = line.split(":")
        if len(fields) < 4:
            continue
        current, latest = fields[2], fields[3]
        package = current.rsplit("@", 1)[0] if "@" in current[1:] else current
        if not package:
            continue
        rows.append((package, current.rsplit("@", 1)[-1], latest.rsplit("@", 1)[-1]))
    return rows


def parse_npm_ls(text: str) -> set[str]:
    """Package names from `npm ls -g --depth=0 --parseable` (the first line is the prefix itself)."""
    names = set()
    for line in text.splitlines()[1:]:
        _, sep, name = line.rpartition("/node_modules/")
        if sep and name:
            names.add(name)
    return names


def _scan_globals(modules: Path) -> set[str]:
    names: set[str] = set()
    if not modules.is_dir():
        return names
    for entry in modules.iterdir():
        if entry.name.startswith("."):
            continue
        if entry.name.startswith("@") and entry.is_dir():
            names.update(f"{entry.name}/{child.name}" for child in entry.iterdir()
                         if (child / "package.json").is_file())
        elif (entry / "package.json").is_file():
            names.add(entry.name)
    return names


def installed_globals(ctx: MachineContext) -> set[str]:
    """Globals in the user npm prefix via `npm ls` (as before); a directory scan when npm is absent.

    One malformed package.json never hides the other packages.
    """
    npm = ctx.local_bin / "npm"
    if os.access(npm, os.X_OK):
        result = ctx.runner([str(npm), "--prefix", str(ctx.npm_prefix), "ls", "-g", "--depth=0", "--parseable"],
                            env=_env(ctx), capture=True, timeout=120)
        if result.stdout.strip():
            return parse_npm_ls(result.stdout.decode("utf-8", errors="replace"))
    return _scan_globals(ctx.npm_prefix / "lib" / "node_modules")


def _run(ctx: MachineContext, argv: Sequence[str], *, capture: bool = False) -> bytes:
    result = ctx.runner(list(argv), env=_env(ctx), capture=capture, timeout=600 if capture else None)
    if not succeeded(result):
        raise ToolchainError(describe_failure(result))
    return result.stdout


def _node_binary(ctx: MachineContext, fnm: str, version: str) -> Path:
    for candidate in (ctx.node_root / "node-versions" / version / "installation" / "bin" / "node",
                      ctx.node_root / "aliases" / "default" / "bin" / "node"):
        if os.access(candidate, os.X_OK):
            return candidate
    result = ctx.runner([fnm, "exec", f"--using={version}", "--", "node", "-p", "process.execPath"],
                        env=_env(ctx), capture=True, timeout=60)
    found = result.stdout.decode("utf-8", errors="replace").strip()
    if succeeded(result) and found and os.access(found, os.X_OK):
        return Path(found)
    raise ToolchainError("Cannot find the node executable installed by fnm.")


def sync_npm_globals(ctx: MachineContext, declared: Sequence[str], actions: list[str],
                     warnings: list[str], *, previously_owned: Sequence[str] = ()) -> None:
    """Install missing, prune undeclared (protecting unmanaged globals on empty declaration), upgrade outdated."""
    npm = str(ctx.local_bin / "npm")
    prefix = ["--prefix", str(ctx.npm_prefix)]
    selected = sorted(set(declared))
    installed = installed_globals(ctx)
    missing = [name for name in selected if name not in installed]
    extra = sorted(installed - set(selected))
    if not selected and extra:
        owned_extra = sorted(set(extra) & set(previously_owned))
        if owned_extra:
            extra = owned_extra
        else:
            # An absent or empty declaration would mark every installed global as undeclared.
            warnings.append("No npm globals are declared; nothing is uninstalled.")
            extra = []
    for name in missing:
        actions.append(f"npm install -g {name}")
        if not ctx.dry_run:
            _run(ctx, [npm, *prefix, "install", "-g", name])
    for name in extra:
        actions.append(f"npm uninstall -g {name}")
        if not ctx.dry_run:
            result = ctx.runner([npm, *prefix, "uninstall", "-g", name], env=_env(ctx), capture=True, timeout=600)
            if not succeeded(result):
                warnings.append(f"npm uninstall {name} failed: {describe_failure(result)}")
    if ctx.dry_run:
        return
    # `npm outdated` exits 1 when something is outdated; only its output matters.
    outdated = ctx.runner([npm, *prefix, "outdated", "-g", "--parseable"], env=_env(ctx), capture=True, timeout=600)
    for package, current, latest in parse_npm_outdated(outdated.stdout.decode("utf-8", errors="replace")):
        if package not in selected or current == latest:
            continue
        actions.append(f"npm upgrade {package} {current} -> {latest}")
        result = ctx.runner([npm, *prefix, "install", "-g", f"{package}@latest"], env=_env(ctx), capture=False)
        if not succeeded(result):
            warnings.append(f"{package} upgrade failed; keeping {current}.")


def _previously_owned_npm(profile: Any) -> list[str]:
    from mpcli.plugins import load_ownership_ledger

    raw = getattr(profile, "state_dir", None)
    if not raw:
        return []
    ledger = load_ownership_ledger(Path(str(raw)).expanduser())
    owned: list[str] = []
    for entry in (ledger.get("plugins") or {}).values():
        if isinstance(entry, dict):
            for pkg in entry.get("npm") or ():
                if isinstance(pkg, str) and pkg not in owned:
                    owned.append(pkg)
    return owned


def run_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None) -> PhaseResult:
    """fnm latest LTS, node/npm/npx links, prune other versions, then npm globals."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    actions: list[str] = []
    warnings: list[str] = []
    prior_npm = _previously_owned_npm(profile)
    try:
        fnm = ensure_formula(profile, ctx, "fnm", "fnm")
        if dry_run:
            actions += ["fnm install --lts", "link node, npm, npx into ~/.local/bin", "uninstall non-LTS Node versions"]
            sync_npm_globals(ctx, active_packages(profile, "npm"), actions, warnings, previously_owned=prior_npm)
            return PhaseResult(name="node", status="changed", actions=tuple(actions), warnings=tuple(warnings))
        for directory in (ctx.local_bin, ctx.node_root, ctx.npm_prefix):
            directory.mkdir(parents=True, exist_ok=True)
        _run(ctx, [fnm, "install", "--lts"], capture=True)
        actions.append("fnm install --lts")
        lts, versions = parse_fnm_list(_run(ctx, [fnm, "list"], capture=True).decode("utf-8", errors="replace"))
        if lts is None:
            raise ToolchainError("Cannot determine the Node version installed by fnm.")
        default = ctx.runner([fnm, "default", lts], env=_env(ctx), capture=True, timeout=60)
        if not succeeded(default):
            warnings.append(f"fnm default {lts} failed: {describe_failure(default)}")
        node = _node_binary(ctx, fnm, lts)
        for name in ("node", "npm", "npx"):
            if os.access(node.parent / name, os.X_OK) and replace_symlink(node.parent / name, ctx.local_bin / name):
                actions.append(f"link {name} -> {node.parent / name}")
        for version in versions:
            if version == lts:
                continue
            actions.append(f"fnm uninstall {version}")
            result = ctx.runner([fnm, "uninstall", version], env=_env(ctx), capture=True, timeout=300)
            if not succeeded(result):
                warnings.append(f"fnm uninstall {version} failed: {describe_failure(result)}")
        sync_npm_globals(ctx, active_packages(profile, "npm"), actions, warnings, previously_owned=prior_npm)
        if not dry_run and getattr(profile, "state_dir", None):
            from mpcli.plugins import clear_pending_pruned_ownership, resolve_profile_plugins

            active_names = [p.name for p in resolve_profile_plugins(profile).plugins if p.active]
            clear_pending_pruned_ownership(Path(str(profile.state_dir)).expanduser(), "npm", active_plugins=active_names)
    except (ToolchainError, OSError, RuntimeError) as exc:
        return PhaseResult(name="node", status="failed", message=str(exc), actions=tuple(actions),
                           warnings=tuple(warnings), exit_code=1)
    return PhaseResult(name="node", status="changed", actions=tuple(actions), warnings=tuple(warnings),
                       message=f"Node {lts}; npm prefix {ctx.npm_prefix}.")


def npm_inventory(profile: Any, ctx: MachineContext) -> tuple[set[str], set[str]]:
    """Declared npm globals and those installed in the user prefix (read-only)."""
    return set(active_packages(profile, "npm")), installed_globals(ctx)
