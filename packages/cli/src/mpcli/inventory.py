"""`macctl list`: selected (user leaves + plugins), dependency, pending-deletion, and missing items."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
from typing import Any

from mpcore.resource import ManifestError
from mpcli.machine import MachineConfigError, MachineContext, machine_context
from mpcli.plugins import ResolvedPlugins, resolve_profile_plugins, run_external_inventory
from mpcli.runner import Runner, succeeded

_WIDTH = 140
_Sets = dict[str, set[str]]


@dataclass
class Inventory:
    """Four sections of group -> items, plugin attribution, the unmanaged Pake audit, and notes."""

    selected: _Sets = field(default_factory=dict)
    dependencies: _Sets = field(default_factory=dict)
    pending: _Sets = field(default_factory=dict)
    missing: _Sets = field(default_factory=dict)
    plugin_sources: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    unmanaged_pake: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready view with sorted items."""
        def section(groups: _Sets) -> dict[str, list[str]]:
            return {key: sorted(items) for key, items in groups.items()}
        payload: dict[str, Any] = {
            "selected": section(self.selected),
            "dependencies": section(self.dependencies),
            "pending_deletion": section(self.pending),
            "missing": section(self.missing),
            "unmanaged_pake": self.unmanaged_pake,
            "notes": self.notes,
        }
        if self.plugin_sources:
            payload["plugin_sources"] = {
                group: {item: list(owners) for item, owners in sorted(items.items())}
                for group, items in sorted(self.plugin_sources.items())
            }
        return payload


def _lines(ctx: MachineContext, argv: list[str]) -> set[str]:
    result = ctx.runner(argv, capture=True, timeout=300)
    if not succeeded(result):
        return set()
    return {line.strip() for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.strip()}


def _short(names: Iterable[str]) -> set[str]:
    return {name.rsplit("/", 1)[-1].strip() for name in names if name.strip()}


def tap_prefixes(names: Iterable[str]) -> set[str]:
    """`owner/repo` of fully qualified `owner/repo/name` entries, excluding core, cask, and `:requirement` lines."""
    taps = set()
    for name in names:
        cleaned = name.strip()
        if not cleaned or cleaned.startswith(":") or any(ch.isspace() for ch in cleaned):
            continue
        parts = cleaned.split("/")
        if len(parts) >= 3:
            tap = f"{parts[0]}/{parts[1]}"
            if tap not in ("homebrew/core", "homebrew/cask"):
                taps.add(tap)
    return taps


def vscode_closure(selected: set[str], installed: set[str], extensions_dir: Path) -> set[str]:
    """Installed extensions reachable from selected ones through extensionDependencies."""
    manifests: dict[str, list[str]] = {}
    if extensions_dir.is_dir():
        for child in extensions_dir.iterdir():
            try:
                data = json.loads((child / "package.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            publisher = str(data.get("publisher", "")).strip().lower()
            name = str(data.get("name", "")).strip().lower()
            if publisher and name:
                manifests[f"{publisher}.{name}"] = [str(dep).strip().lower()
                                                    for dep in data.get("extensionDependencies", []) if str(dep).strip()]
    installed_lower = {item.lower() for item in installed}
    stack = [item.lower() for item in selected if item.lower() in installed_lower]
    seen: set[str] = set()
    while stack:
        extension = stack.pop()
        if extension in seen or extension not in installed_lower:
            continue
        seen.add(extension)
        stack.extend(dep for dep in manifests.get(extension, []) if dep in installed_lower and dep not in seen)
    return seen


def _brew_groups(
    ctx: MachineContext, inventory: Inventory, resolved: ResolvedPlugins, *, profile: Any = None
) -> None:
    from mpcli.brew import detect_self_homebrew_pin, find_brew, load_homebrew, merge_brew_declaration

    try:
        loaded = load_homebrew(ctx)
    except (ManifestError, MachineConfigError) as exc:
        loaded = None
        inventory.notes.append(f"Homebrew declaration unavailable: {exc}")
    user_decl = loaded[0] if loaded else None
    declaration = merge_brew_declaration(
        user_decl,
        resolved.requires,
        profile=profile,
        self_pins=detect_self_homebrew_pin(),
    )
    raw_formulae = set(declaration.formulae)
    raw_casks = set(declaration.casks)
    sel_formula, sel_cask = _short(raw_formulae), _short(raw_casks)
    sel_tap = set(declaration.taps)
    sel_vscode = set(declaration.vscode)
    brew = find_brew()
    on_request = dependency = casks = taps = deps_raw = set()
    if brew is not None:
        on_request = _lines(ctx, [brew, "list", "--formula", "--installed-on-request", "-1"])
        dep_result = ctx.runner([brew, "list", "--formula", "--no-installed-on-request", "-1"],
                                capture=True, timeout=300)
        if succeeded(dep_result):
            dependency = {
                line.strip()
                for line in dep_result.stdout.decode("utf-8", errors="replace").splitlines()
                if line.strip()
            }
        else:
            dependency = _lines(ctx, [brew, "list", "--formula", "--installed-as-dependency", "-1"])
        casks = _lines(ctx, [brew, "list", "--cask", "-1"])
        taps = _lines(ctx, [brew, "tap"])
        roots = sorted(raw_formulae | raw_casks)
        if roots:
            deps_raw = _lines(ctx, [brew, "deps", "--union", "--full-name", "--installed", "--include-requirements",
                                    *roots])
    formula_total = on_request | dependency
    dep_names = _short(deps_raw)
    dep_formula = (dep_names & formula_total) - sel_formula
    dep_cask = (dep_names & casks) - sel_cask
    keep_formula = (sel_formula & formula_total) | dep_formula
    keep_cask = (sel_cask & casks) | dep_cask
    keep_tap = sel_tap | tap_prefixes(raw_formulae) | tap_prefixes(raw_casks) | tap_prefixes(deps_raw)
    code = shutil.which("code")
    vscode_installed = _lines(ctx, [code, "--list-extensions"]) if code else set()
    vscode_keep = vscode_closure(sel_vscode, vscode_installed, ctx.home / ".vscode" / "extensions")
    inventory.selected.update({"brew/formula": sel_formula, "brew/cask": sel_cask, "brew/tap": sel_tap,
                               "vscode/extension": sel_vscode})
    inventory.dependencies.update({"brew/formula": dep_formula, "brew/cask": dep_cask,
                                   "brew/tap": keep_tap - sel_tap, "vscode/extension": vscode_keep - sel_vscode})
    inventory.pending.update({"brew/formula": formula_total - keep_formula, "brew/cask": casks - keep_cask,
                              "brew/tap": taps - keep_tap, "vscode/extension": vscode_installed - vscode_keep})
    inventory.missing.update({"brew/formula": sel_formula - formula_total, "brew/cask": sel_cask - casks,
                              "brew/tap": sel_tap - taps, "vscode/extension": sel_vscode - vscode_installed})


def _guarded(inventory: Inventory, label: str, collect: Callable[[], Any], default: Any) -> Any:
    try:
        return collect()
    except (ManifestError, MachineConfigError, OSError, RuntimeError, ValueError) as exc:
        inventory.notes.append(f"{label} unavailable: {exc}")
        return default


def _external_inventories(profile: Any, inventory: Inventory, runner: Runner | None, resolved: ResolvedPlugins) -> None:
    """Invoke configured plugin and profile `external_inventory` commands and merge their JSON sections."""
    for spec in resolved.inventory:
        try:
            data = run_external_inventory(spec, profile, runner=runner, resolved=resolved)
        except Exception as exc:  # noqa: BLE001 - a provider failure must not hide other groups
            inventory.notes.append(f"{spec.name} inventory unavailable: {type(exc).__name__}: {exc}")
            continue
        if data is None:
            inventory.notes.append(f"{spec.name} inventory skipped: binary not installed.")
            continue
        for section, target in (
            ("selection", inventory.selected),
            ("selected", inventory.selected),
            ("dependencies", inventory.dependencies),
            ("pending_deletion", inventory.pending),
            ("pending", inventory.pending),
            ("missing", inventory.missing),
        ):
            groups = data.get(section)
            if isinstance(groups, dict):
                for group, items in groups.items():
                    target[group] = set(items)


def collect_inventory(profile: Any, *, runner: Runner | None = None) -> Inventory:
    """Gather declared (user leaves + plugins) and observed state for every group (read-only)."""
    from mpcli.installers.apps import pake_inventory
    from mpcli.shell import plugin_inventory
    from mpcli.toolchains.node import npm_inventory
    from mpcli.toolchains.python import python_inventory
    from mpcli.toolchains.rust import cargo_inventory

    ctx = machine_context(profile, runner=runner)
    inventory = Inventory()
    resolved = _guarded(inventory, "plugins", lambda: resolve_profile_plugins(profile), ResolvedPlugins())
    if resolved.sources_by_item:
        inventory.plugin_sources = {
            group: {item: list(owners) for item, owners in items.items()}
            for group, items in resolved.sources_by_item.items()
        }
    _brew_groups(ctx, inventory, resolved, profile=profile)
    plugins_sel, plugins_ins = _guarded(inventory, "zsh plugins", lambda: plugin_inventory(ctx), (set(), set()))
    py_sel, py_ins, py_keep = _guarded(
        inventory, "python", lambda: python_inventory(ctx, profile=profile, resolved=resolved), (set(), set(), set())
    )
    npm_sel, npm_ins = _guarded(inventory, "npm", lambda: npm_inventory(profile, ctx, resolved=resolved), (set(), set()))
    cargo_sel, cargo_ins = _guarded(inventory, "cargo", lambda: cargo_inventory(profile, ctx, resolved=resolved), (set(), set()))
    pake_sel, pake_ins, unmanaged = _guarded(inventory, "pake", lambda: pake_inventory(ctx), (set(), set(), []))
    plugin_keep = plugins_sel & plugins_ins
    inventory.selected.update({"zsh/plugin": plugins_sel, "python/top-level": py_sel, "npm/global": npm_sel,
                               "cargo/binary": cargo_sel, "pake/app": pake_sel})
    inventory.dependencies.update({"zsh/plugin": set(), "python/package": py_keep - py_sel})
    inventory.pending.update({"zsh/plugin": plugins_ins - plugin_keep, "python/package": py_ins - py_keep,
                              "npm/global": npm_ins - npm_sel, "cargo/binary": cargo_ins - cargo_sel,
                              "pake/app": pake_ins - pake_sel})
    inventory.missing.update({"zsh/plugin": plugins_sel - plugins_ins, "python/top-level": py_sel - py_ins,
                              "npm/global": npm_sel - npm_ins, "cargo/binary": cargo_sel - cargo_ins,
                              "pake/app": pake_sel - pake_ins})
    _external_inventories(profile, inventory, runner, resolved)
    inventory.unmanaged_pake = sorted(unmanaged)
    return inventory


_BUILTIN_SECTION_ORDER = {
    "selected": ("brew/formula", "brew/cask", "brew/tap", "vscode/extension", "zsh/plugin", "python/top-level",
                 "npm/global", "cargo/binary", "pake/app"),
    "dependencies": ("brew/formula", "brew/cask", "brew/tap", "vscode/extension", "zsh/plugin", "python/package"),
    "pending": ("brew/formula", "brew/cask", "brew/tap", "vscode/extension", "zsh/plugin", "python/package",
                "npm/global", "cargo/binary", "pake/app"),
    "missing": ("brew/formula", "brew/cask", "brew/tap", "vscode/extension", "zsh/plugin", "python/top-level",
                "npm/global", "cargo/binary", "pake/app"),
}


def _ordered_labels(section: str, groups: _Sets) -> list[str]:
    base = list(_BUILTIN_SECTION_ORDER[section])
    extras = sorted(key for key in groups if key not in base)
    return base + extras


def dense_group(label: str, items: Iterable[str], width: int = _WIDTH) -> list[str]:
    """`[label] (n) a, b, ...` wrapped at width with a hanging indent; nothing for an empty group."""
    ordered = sorted(items)
    if not ordered:
        return []
    prefix = f"[{label}] ({len(ordered)}) "
    lines, line = [], prefix
    for position, item in enumerate(ordered):
        chunk = item if position == 0 else ", " + item
        if len(line) + len(chunk) > width and position:
            lines.append(line)
            line = " " * len(prefix) + item
        else:
            line += chunk
    lines.append(line)
    return lines


def render_inventory(inventory: Inventory) -> str:
    """Human-readable report with built-in groups first, followed by any external inventory groups."""
    out: list[str] = []
    titles = (("selected", "Selected", inventory.selected), ("dependencies", "Dependencies", inventory.dependencies),
              ("pending", "Pending deletion", inventory.pending))
    for key, title, groups in titles:
        labels = _ordered_labels(key, groups)
        total = sum(len(groups.get(label, ())) for label in labels)
        out.append(f"=== {title} ({total}) ===")
        for label in labels:
            out += dense_group(label, groups.get(label, ()))
        if total == 0 and key != "selected":
            out.append("(empty)")
        out.append("")
    if inventory.plugin_sources:
        plugin_total = sum(len(items) for items in inventory.plugin_sources.values())
        out.append(f"=== Contributed by plugins ({plugin_total}) ===")
        for group, items in sorted(inventory.plugin_sources.items()):
            rendered = [f"{item} ({'+'.join(owners)})" for item, owners in sorted(items.items())]
            out += dense_group(group, rendered)
        out.append("")
    if inventory.unmanaged_pake:
        out.append(f"=== Unmanaged Pake apps ({len(inventory.unmanaged_pake)}) ===")
        out.append("    (bundle id com.pake.* but outside ~/Applications or without a managed record; "
                   "remove by hand after checking)")
        out += [f"    {path}" for path in inventory.unmanaged_pake]
        out.append("")
    missing_labels = _ordered_labels("missing", inventory.missing)
    total = sum(len(inventory.missing.get(label, ())) for label in missing_labels)
    out.append(f"=== Missing ({total}) ===")
    for label in missing_labels:
        out += dense_group(label, inventory.missing.get(label, ()))
    if total == 0:
        out.append("(empty)")
    out += [f"note: {note}" for note in inventory.notes]
    return "\n".join(out)
