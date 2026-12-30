"""Node LTS via fnm under ~/.local/share/node and npm globals in the user npm prefix."""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import re
from typing import Any

from packaging.version import InvalidVersion, Version

from mpcli.machine import MachineContext, machine_context, offline_requested
from mpcli.manifest import active_packages, inspect_managed_packages
from mpcli.phases import PhaseResult
from mpcli.runner import Runner, checked_run, describe_failure, succeeded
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


def installed_globals(ctx: MachineContext) -> set[str]:
    """Globals in the user npm prefix via `npm ls` (as before); a directory scan when npm is absent.

    One malformed package.json never hides the other packages.
    """
    return inspect_managed_packages(
        "npm",
        ctx.npm_prefix,
        binary=ctx.local_bin / "npm",
        runner=lambda argv: ctx.runner(list(argv), env=_env(ctx), capture=True, timeout=120),
        strict=False,
    )


def _run(ctx: MachineContext, argv: Sequence[str], *, capture: bool = False) -> bytes:
    return checked_run(ctx.runner, argv, env=_env(ctx), capture=capture, error_cls=ToolchainError).stdout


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
                     warnings: list[str], *, previously_owned: Sequence[str] = ()) -> bool:
    """Reconcile npm globals; return False if a nonfatal npm operation failed."""
    complete = True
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
                complete = False
                warnings.append(f"npm uninstall {name} failed: {describe_failure(result)}")
    if ctx.dry_run:
        return complete
    # `npm outdated` exits 1 with rows when something is outdated; other failures are not a complete sync.
    outdated = ctx.runner([npm, *prefix, "outdated", "-g", "--parseable"], env=_env(ctx), capture=True, timeout=600)
    rows = parse_npm_outdated(outdated.stdout.decode("utf-8", errors="replace"))
    if outdated.timed_out or (outdated.returncode != 0 and not (outdated.returncode == 1 and rows)):
        warnings.append(f"npm outdated failed: {describe_failure(outdated)}")
        return False
    for package, current, latest in rows:
        if package not in selected or current == latest:
            continue
        actions.append(f"npm upgrade {package} {current} -> {latest}")
        result = ctx.runner([npm, *prefix, "install", "-g", f"{package}@latest"], env=_env(ctx), capture=False)
        if not succeeded(result):
            complete = False
            warnings.append(f"{package} upgrade failed; keeping {current}.")
    return complete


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


def _clean_npm_cache(ctx: MachineContext, node: Path, actions: list[str], warnings: list[str]) -> None:
    if not os.access(node.with_name("npm"), os.X_OK):
        warnings.append("could not clean npm cache: managed Node installation has no npm executable")
        return
    try:
        _run(ctx, [str(ctx.local_bin / "npm"), "--prefix", str(ctx.npm_prefix), "cache", "clean", "--force"],
             capture=True)
    except (OSError, RuntimeError) as exc:
        warnings.append(f"could not clean npm cache: {exc}")
    else:
        actions.append("cleaned npm cache")


def run_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
              offline: bool | None = None) -> PhaseResult:
    """Sync fnm LTS and npm globals, then discard the npm download cache when online."""
    from mpcli.plugins import clear_pending_pruned_ownership, resolve_profile_plugins

    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    actions: list[str] = []
    warnings: list[str] = []
    prior_npm = _previously_owned_npm(profile)
    resolved_plugins = resolve_profile_plugins(profile)
    try:
        fnm = ensure_formula(profile, ctx, "fnm", "fnm")
        if dry_run:
            actions += ["fnm install --lts", "link node, npm, npx into ~/.local/bin", "uninstall non-LTS Node versions"]
            sync_npm_globals(
                ctx, active_packages(profile, "npm", resolved=resolved_plugins), actions, warnings, previously_owned=prior_npm
            )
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
        complete = succeeded(default)
        for version in versions:
            if version == lts:
                continue
            actions.append(f"fnm uninstall {version}")
            result = ctx.runner([fnm, "uninstall", version], env=_env(ctx), capture=True, timeout=300)
            if not succeeded(result):
                complete = False
                warnings.append(f"fnm uninstall {version} failed: {describe_failure(result)}")
        globals_synced = sync_npm_globals(
            ctx, active_packages(profile, "npm", resolved=resolved_plugins), actions, warnings, previously_owned=prior_npm
        )
        if not dry_run and getattr(profile, "state_dir", None):
            active_names = [p.name for p in resolved_plugins.plugins if p.active]
            clear_pending_pruned_ownership(Path(str(profile.state_dir)).expanduser(), "npm", active_plugins=active_names)
        if complete and globals_synced and not offline_requested(profile, offline):
            _clean_npm_cache(ctx, node, actions, warnings)
    except (ToolchainError, OSError, RuntimeError) as exc:
        return PhaseResult(name="node", status="failed", message=str(exc), actions=tuple(actions),
                           warnings=tuple(warnings), exit_code=1)
    return PhaseResult(name="node", status="changed", actions=tuple(actions), warnings=tuple(warnings),
                       message=f"Node {lts}; npm prefix {ctx.npm_prefix}.")


def npm_inventory(profile: Any, ctx: MachineContext, *, resolved: Any | None = None) -> tuple[set[str], set[str]]:
    """Declared npm globals and those installed in the user prefix (read-only)."""
    return set(active_packages(profile, "npm", resolved=resolved)), installed_globals(ctx)
