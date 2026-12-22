"""Shared Claude Code settings.json transaction and user-scope MCP registration engine.

Provides the locked CAS settings reconciler, declarative fragment compiler, and
user-scope MCP registry reconciler at the ``mpcore`` boundary so standalone plugins
(such as Canvas and Colab) never need to import ``mpclaude``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from mpcore.fs import DigestMismatchError, file_lock, sha256_hex, write_file_locked
from mpcore.plugin_manifest import (
    CLAUDE_MCP_OWNERSHIP_FILENAME,
    claude_mcp_lock_path,
    claude_mcp_ownership_path,
    claude_settings_lock_path,
    preserve_or_tighten_mode,
)
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import ApplyReport, PlanAction, ReconcilePlan, ResourceItem
from mpcore.reconcile import Reconciler as ReconcileEngine

ROTATE_KEEP = 20
PERMISSION_LISTS = ("allow", "ask", "deny")
_FRAGMENT_SUFFIXES = (".json", ".toml")

_SECRET_NAME = re.compile(
    r"authorization|cookie|credential|token|secret|password|passwd|api[-_ ]?key|access[-_ ]?key"
    r"|private[-_ ]?key|(?:^|[-_])auth$|^--?key$",
    re.IGNORECASE,
)
_ENV_REFERENCE = re.compile(r"(?:(?:bearer|basic)[ \t]+)?\$\{[A-Za-z_][A-Za-z0-9_]*\}", re.IGNORECASE | re.ASCII)
_AUTH_VALUE = re.compile(r"(?:^|[\s=:])(?:bearer|basic)\s+\S", re.IGNORECASE)
_ARG_ASSIGNMENT = re.compile(r"(?<![^\s=])([\w.-]+)(?=([ \t]*[=:][ \t]*|[ \t]+))")
_UNSAFE_ARGV = "MCP credentials in command arguments must use upstream environment references."
_ALLOWED_MCP_FIELDS = frozenset({"type", "command", "args", "env", "headers", "url"})
_UNMANAGED_HINT = " (remove the existing entry from ~/.claude.json or let mactrl own it)"
CLI_TIMEOUT = 90.0


# ── Settings.json path, I/O, and CAS backup ──────────────────────────────


class OutsideKeysError(ValueError):
    """A declared value collides with an explicit value the owner may not replace."""

    def __init__(self, outside_keys: Sequence[str]) -> None:
        self.outside_keys = tuple(sorted(set(outside_keys)))
        super().__init__(
            "Settings contain explicit values that differ from the declaration: "
            + ", ".join(self.outside_keys)
        )


def config_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return Claude Code's configuration home: ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``."""
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    home = Path(source.get("HOME") or Path.home())
    return Path(configured).expanduser() if configured else home / ".claude"


def settings_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the user-scope ``settings.json`` path under :func:`config_dir`."""
    return config_dir(env) / "settings.json"


def _read_settings(path: Path) -> tuple[dict[str, Any], bytes | None]:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {}, None
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{path} is not a regular file.")
    raw = path.read_bytes()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return doc, raw


def load_settings(path: Path | str) -> dict[str, Any]:
    """Read settings; a missing file is ``{}``; unparsable or non-object content raises ValueError."""
    data, _ = _read_settings(Path(path))
    return data


def render_settings(data: Mapping[str, Any]) -> bytes:
    """Return the canonical on-disk bytes for a settings document."""
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _rotate_backup(path: Path, rotate_dir: Path, keep: int) -> None:
    rotate_dir.mkdir(parents=True, exist_ok=True)
    millis = int(time.time() * 1000)
    sequences = [item.stem.rpartition("-")[2] for item in rotate_dir.glob(f"{millis}-*.json")]
    number = max((int(seq) for seq in sequences if seq.isdigit()), default=-1) + 1
    shutil.copy2(path, rotate_dir / f"{millis}-{number:03d}.json")
    copies = sorted(rotate_dir.glob("*.json"))
    for stale in copies[:-keep] if keep > 0 else copies:
        stale.unlink()


def save_settings(
    path: Path | str,
    data: Mapping[str, Any],
    *,
    expected: bytes | None,
    rotate_dir: Path | str | None = None,
    keep: int = ROTATE_KEEP,
    already_locked: bool = False,
) -> None:
    """Back up the current file and atomically write ``data`` if the disk still holds ``expected``."""
    target = Path(path)

    def _commit() -> None:
        try:
            current = target.read_bytes()
        except FileNotFoundError:
            current = None
        if current != expected:
            raise DigestMismatchError(
                "Settings changed since they were read.",
                expected_digest=None if expected is None else sha256_hex(expected),
                actual_digest=None if current is None else sha256_hex(current),
            )
        target_mode = preserve_or_tighten_mode(target, default_mode=0o600, max_mode=0o600)
        if current is not None:
            shutil.copy2(target, target.with_name(target.name + ".bak"))
            if rotate_dir is not None:
                _rotate_backup(target, Path(rotate_dir), keep)
        write_file_locked(
            target,
            render_settings(data),
            mode="atomic",
            file_mode=target_mode,
            expected_digest=None if expected is None else sha256_hex(expected),
            already_locked=True,
        )

    if already_locked:
        _commit()
    else:
        with file_lock(claude_settings_lock_path(target)):
            _commit()


# ── Hooks ────────────────────────────────────────────────────────────────


def _is_ours(inner: Any, markers: Sequence[str]) -> bool:
    return (
        isinstance(inner, dict)
        and inner.get("type") == "command"
        and any(marker in (inner.get("command") or "") for marker in markers)
    )


def split_hook_entries(entries: Sequence[Any], markers: Sequence[str]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Split one event's entries into (foreign entries, our entries) by command marker."""
    kept: list[Any] = []
    mine: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            kept.append(entry)
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list):
            ours = [item for item in inner if _is_ours(item, markers)]
            rest = [item for item in inner if not _is_ours(item, markers)]
            if ours:
                mine.append({"matcher": entry.get("matcher"), "hooks": deepcopy(ours)})
            if rest:
                kept.append({**entry, "hooks": rest})
            elif not ours:
                kept.append(entry)
        elif _is_ours(entry, markers):
            mine.append(deepcopy(entry))
        else:
            kept.append(entry)
    return kept, mine


def _event_entries(hooks: Mapping[str, Any], event: str) -> list[Any]:
    entries = hooks.get(event)
    if not isinstance(entries, list):
        return [entries] if entries else []
    return entries


def merge_hooks(
    data: dict[str, Any],
    wants: Mapping[str, Mapping[str, Any]],
    markers: Sequence[str],
    *,
    uninstall: bool = False,
) -> tuple[bool, bool, list[str]]:
    """Reconcile our hook entries in place; return (changed, found_any, stale_events)."""
    if not markers or any(not isinstance(marker, str) or not marker for marker in markers):
        raise ValueError("Hook markers must be nonempty strings.")
    hooks = data.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise ValueError("settings.hooks must be an object.")
    hooks = dict(hooks or {})
    changed, found_any, stale = False, False, []
    for event, want in wants.items():
        raw_entries = hooks.get(event)
        if raw_entries is not None and not isinstance(raw_entries, list):
            raise ValueError(f"settings.hooks.{event} must be a list.")
        kept, mine = split_hook_entries(_event_entries(hooks, event), markers)
        found_any = found_any or bool(mine)
        if uninstall:
            if not mine:
                continue
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
            changed = True
            continue
        if mine == [want]:
            continue
        if mine:
            stale.append(event)
        hooks[event] = [json.loads(json.dumps(want)), *kept]
        changed = True
    for event in [name for name in list(hooks) if name not in wants]:
        kept, mine = split_hook_entries(_event_entries(hooks, event), markers)
        if not mine:
            continue
        found_any = True
        if not uninstall:
            stale.append(event)
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
        changed = True
    if changed:
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
    return changed, found_any, stale


def inspect_hooks(
    data: Mapping[str, Any],
    wants: Mapping[str, Mapping[str, Any]],
    markers: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Read-only per-event state using the same predicate as :func:`merge_hooks`."""
    hooks = data.get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for event, want in wants.items():
        kept, mine = split_hook_entries(_event_entries(hooks, event), markers)
        out[event] = {
            "on": mine == [want],
            "stale": bool(mine) and mine != [want],
            "foreign": len(kept),
            "want": deepcopy(dict(want)),
            "actual": mine[0] if mine else None,
        }
    return out


# ── Values and permissions ───────────────────────────────────────────────


def _equals(want: Any) -> Callable[[Any], bool]:
    return lambda value: type(value) is type(want) and value == want


@dataclass(frozen=True)
class ValueRule:
    """Assert ``want`` at a nested key path; ``accepts`` decides whether a present value complies."""

    path: tuple[str, ...]
    want: Any
    accepts: Callable[[Any], bool] | None = None
    remove_on_uninstall: bool = True

    def complies(self, value: Any) -> bool:
        """Return whether ``value`` satisfies this rule."""
        return (self.accepts or _equals(self.want))(value)

    @property
    def dotted(self) -> str:
        """Return the dot-joined settings path."""
        return ".".join(self.path)


def truthy_string(value: Any) -> bool:
    """Claude Code's truthy env spelling: a string in 1/true/yes/on (case-insensitive)."""
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


def falsy_string(value: Any) -> bool:
    """Claude Code's falsy env spelling: a string in 0/false/no/off (case-insensitive)."""
    return isinstance(value, str) and value.strip().lower() in {"0", "false", "no", "off"}


def integer_at_least(minimum: int) -> Callable[[Any], bool]:
    """Accept a positive integer (or digit string) not smaller than ``minimum``."""

    def accepts(value: Any) -> bool:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("Timeout settings must be positive integers.")
        try:
            number = int(value)
        except ValueError:
            raise ValueError("Timeout settings must be positive integers.") from None
        if number <= 0:
            raise ValueError("Timeout settings must be positive integers.")
        return number >= minimum

    return accepts


_FRAGMENT_ACCEPTS: dict[str, Callable[[Any], bool]] = {
    "truthy_string": truthy_string,
    "falsy_string": falsy_string,
}


def _parent(data: dict[str, Any], path: tuple[str, ...], *, create: bool) -> dict[str, Any] | None:
    node: Any = data
    for key in path[:-1]:
        child = node.get(key)
        if child is None:
            if not create:
                return None
            child = {}
            node[key] = child
        if not isinstance(child, dict):
            raise ValueError(f"settings.{key} must be an object.")
        node = child
    return node


def assert_value(
    data: dict[str, Any],
    rule: ValueRule,
    *,
    replace: bool = False,
    uninstall: bool = False,
) -> bool:
    """Apply one value rule in place; return whether the document changed."""
    parent = _parent(data, rule.path, create=False)
    key = rule.path[-1]
    present = parent is not None and key in parent
    if uninstall:
        if present and rule.remove_on_uninstall and _equals(rule.want)(parent[key]):
            del parent[key]
            return True
        return False
    if present and rule.complies(parent[key]):
        return False
    if present and not replace:
        raise OutsideKeysError((rule.dotted,))
    target = _parent(data, rule.path, create=True)
    if target is None:
        raise ValueError(f"settings.{rule.dotted} has no parent object.")
    target[key] = deepcopy(rule.want)
    return True


@dataclass(frozen=True)
class PermissionRules:
    """Permission rule strings owned by exact membership."""

    allow: tuple[str, ...] = ()
    ask: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def items(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Return non-empty ``(list_name, rules)`` pairs."""
        return tuple((name, getattr(self, name)) for name in PERMISSION_LISTS if getattr(self, name))


def merge_permissions(data: dict[str, Any], rules: PermissionRules, *, uninstall: bool = False) -> bool:
    """Append missing rules (or remove ours) without touching foreign rules; return changed."""
    perms = data.get("permissions")
    if perms is not None and not isinstance(perms, dict):
        raise ValueError("settings.permissions must be an object.")
    perms = dict(perms or {})
    changed = False
    for name, wanted in rules.items():
        current = perms.get(name)
        if current is not None and not isinstance(current, list):
            raise ValueError(f"settings.permissions.{name} must be an array.")
        current = list(current or [])
        if uninstall:
            kept = [rule for rule in current if rule not in wanted]
            if len(kept) != len(current):
                changed = True
                if kept:
                    perms[name] = kept
                else:
                    perms.pop(name, None)
            continue
        missing = [rule for rule in wanted if rule not in current]
        if missing:
            perms[name] = current + missing
            changed = True
    if changed:
        if perms:
            data["permissions"] = perms
        else:
            data.pop("permissions", None)
    return changed


def inspect_permissions(data: Mapping[str, Any], rules: PermissionRules) -> dict[str, bool]:
    """Read-only: whether every owned rule is present in each permission list."""
    perms = data.get("permissions")
    perms = perms if isinstance(perms, dict) else {}
    out = {}
    for name, wanted in rules.items():
        current = perms.get(name)
        current = current if isinstance(current, list) else []
        out[name] = all(rule in current for rule in wanted)
    return out


# ── Declarations, fragments, and reconciliation ──────────────────────────


@dataclass(frozen=True)
class SettingsDeclaration:
    """One owner's hooks, values and permission rules plus display metadata."""

    owner: str
    title: str = ""
    hooks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    markers: tuple[str, ...] = ()
    values: tuple[ValueRule, ...] = ()
    permissions: PermissionRules = PermissionRules()
    labels: Mapping[str, str] = field(default_factory=dict)
    why: Mapping[str, str] = field(default_factory=dict)
    risk_off: Mapping[str, str] = field(default_factory=dict)
    confirm_off: bool = False

    def __post_init__(self) -> None:
        if not self.owner:
            raise ValueError("A settings declaration needs an owner.")
        if self.hooks and not self.markers:
            raise ValueError("Hook declarations need at least one claim marker.")


@dataclass(frozen=True)
class SettingsReport:
    """Outcome of one reconciliation pass."""

    path: str
    changed: bool
    written: bool
    owners_changed: tuple[str, ...]
    stale_events: Mapping[str, tuple[str, ...]]
    errors: Mapping[str, str]


def apply_declaration(
    data: dict[str, Any],
    decl: SettingsDeclaration,
    *,
    replace: bool = False,
    uninstall: bool = False,
) -> tuple[bool, list[str]]:
    """Apply one declaration in place; return (changed, stale hook events)."""
    changed, stale = False, []
    if decl.hooks:
        hook_changed, _found, stale = merge_hooks(data, decl.hooks, decl.markers, uninstall=uninstall)
        changed = changed or hook_changed
    conflicts = []
    for rule in decl.values:
        try:
            changed = assert_value(data, rule, replace=replace, uninstall=uninstall) or changed
        except OutsideKeysError as exc:
            conflicts.extend(exc.outside_keys)
    if decl.permissions.items():
        changed = merge_permissions(data, decl.permissions, uninstall=uninstall) or changed
    if conflicts:
        raise OutsideKeysError(conflicts)
    return changed, stale


def inspect_declaration(data: Mapping[str, Any], decl: SettingsDeclaration) -> dict[str, Any]:
    """Read-only compliance of one declaration (hook events, values, permission lists)."""
    values = {}
    for rule in decl.values:
        try:
            parent = _parent(deepcopy(dict(data)), rule.path, create=False)
            present = parent is not None and rule.path[-1] in parent
            values[rule.dotted] = bool(present and rule.complies(parent[rule.path[-1]]))
        except ValueError:
            values[rule.dotted] = False
    hooks = inspect_hooks(data, decl.hooks, decl.markers) if decl.hooks else {}
    perms = inspect_permissions(data, decl.permissions)
    on = all(item["on"] for item in hooks.values()) and all(values.values()) and all(perms.values())
    return {
        "owner": decl.owner,
        "title": decl.title,
        "on": on,
        "hooks": hooks,
        "values": values,
        "permissions": perms,
    }


def _resolve_fragment_command(
    entry: Mapping[str, Any],
    *,
    bin_dir: Path | None,
    command_resolver: Callable[[str, tuple[str, ...]], str] | None,
) -> str:
    raw = entry.get("command")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Fragment hook entry must specify a nonempty 'command' string.")
    args = entry.get("args", ())
    if not isinstance(args, (list, tuple)) or any(not isinstance(a, str) for a in args):
        raise ValueError("Fragment hook 'args' must be a list of strings.")
    if Path(raw).is_absolute() or " " in raw:
        return " ".join((raw, *(shlex.quote(a) for a in args))) if args else raw
    if command_resolver is not None:
        return command_resolver(raw, tuple(args))
    if bin_dir is not None:
        return " ".join(shlex.quote(part) for part in (str(Path(bin_dir) / raw), *args))
    return " ".join(shlex.quote(part) for part in (raw, *args))


def _compile_fragment_hook(
    event: str,
    spec: Any,
    *,
    bin_dir: Path | None,
    command_resolver: Callable[[str, tuple[str, ...]], str] | None,
) -> dict[str, object]:
    if not isinstance(spec, Mapping):
        raise ValueError(f"Fragment hook for {event!r} must be a mapping.")
    matcher = spec.get("matcher")
    if matcher is not None and not isinstance(matcher, str):
        raise ValueError(f"Fragment hook matcher for {event!r} must be a string or null.")
    if "hooks" in spec and isinstance(spec["hooks"], list):
        normalized = []
        for item in spec["hooks"]:
            if not isinstance(item, Mapping):
                raise ValueError(f"Fragment hook command item for {event!r} must be a mapping.")
            cmd = _resolve_fragment_command(item, bin_dir=bin_dir, command_resolver=command_resolver)
            normalized.append({
                "type": str(item.get("type", "command")),
                "command": cmd,
                "timeout": float(item.get("timeout", 10.0)),
            })
        return {"matcher": matcher, "hooks": normalized}
    cmd = _resolve_fragment_command(spec, bin_dir=bin_dir, command_resolver=command_resolver)
    return {"matcher": matcher, "hooks": [{"type": "command", "command": cmd, "timeout": float(spec.get("timeout", 10.0))}]}


def _compile_fragment_values(raw_values: Any) -> tuple[ValueRule, ...]:
    if raw_values is None:
        return ()
    if not isinstance(raw_values, (list, tuple)):
        raise ValueError("Fragment 'values' must be a list.")
    rules: list[ValueRule] = []
    for item in raw_values:
        if not isinstance(item, Mapping):
            raise ValueError("Each fragment value rule must be a mapping.")
        path = item.get("path")
        if isinstance(path, str):
            parts = tuple(p for p in path.split(".") if p)
        elif isinstance(path, (list, tuple)) and all(isinstance(p, str) and p for p in path):
            parts = tuple(path)
        else:
            raise ValueError("Fragment value rule 'path' must be a non-empty list of strings.")
        if not parts:
            raise ValueError("Fragment value rule 'path' cannot be empty.")
        if "want" not in item:
            raise ValueError("Fragment value rule requires 'want'.")
        accepts_name = item.get("accepts")
        accepts: Callable[[Any], bool] | None = None
        if accepts_name is not None:
            if accepts_name not in _FRAGMENT_ACCEPTS:
                raise ValueError(f"Unsupported fragment accepts predicate: {accepts_name!r}")
            accepts = _FRAGMENT_ACCEPTS[accepts_name]
        rules.append(ValueRule(parts, item["want"], accepts, bool(item.get("remove_on_uninstall", True))))
    return tuple(rules)


def compile_settings_fragment(
    data: Mapping[str, Any],
    *,
    bin_dir: Path | None = None,
    extra_markers: Mapping[str, Sequence[str]] | None = None,
    command_resolver: Callable[[str, tuple[str, ...]], str] | None = None,
) -> SettingsDeclaration:
    """Compile a declarative JSON/TOML/dict settings fragment into a :class:`SettingsDeclaration`."""
    if not isinstance(data, Mapping):
        raise ValueError("Settings fragment must be a mapping.")
    owner = data.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("Settings fragment requires a nonempty string 'owner'.")
    title = str(data.get("title") or "")
    raw_hooks = data.get("hooks") or {}
    if not isinstance(raw_hooks, Mapping):
        raise ValueError("Settings fragment 'hooks' must be a mapping.")
    hooks = {
        str(event): _compile_fragment_hook(str(event), spec, bin_dir=bin_dir, command_resolver=command_resolver)
        for event, spec in raw_hooks.items()
    }
    raw_markers = data.get("markers") or ()
    if not isinstance(raw_markers, (list, tuple)) or any(not isinstance(m, str) or not m for m in raw_markers):
        raise ValueError("Settings fragment 'markers' must be a list of nonempty strings.")
    extra = tuple((extra_markers or {}).get(owner, ()))
    markers = tuple(dict.fromkeys((*raw_markers, *extra))) if (raw_markers or extra) else ()

    raw_perms = data.get("permissions") or {}
    if not isinstance(raw_perms, Mapping):
        raise ValueError("Settings fragment 'permissions' must be a mapping.")
    perm_lists: dict[str, tuple[str, ...]] = {}
    for key in PERMISSION_LISTS:
        vals = raw_perms.get(key) or ()
        if not isinstance(vals, (list, tuple)) or any(not isinstance(r, str) for r in vals):
            raise ValueError(f"Settings fragment 'permissions.{key}' must be a list of strings.")
        perm_lists[key] = tuple(vals)

    def _str_map(field_name: str) -> dict[str, str]:
        raw = data.get(field_name) or {}
        if not isinstance(raw, Mapping):
            raise ValueError(f"Settings fragment {field_name!r} must be a mapping.")
        return {str(k): str(v) for k, v in raw.items()}

    return SettingsDeclaration(
        owner=owner,
        title=title,
        hooks=hooks,
        markers=markers,
        values=_compile_fragment_values(data.get("values")),
        permissions=PermissionRules(**perm_lists),
        labels=_str_map("labels"),
        why=_str_map("why"),
        risk_off=_str_map("risk_off"),
        confirm_off=bool(data.get("confirm_off", False)),
    )


def load_fragment_file(path: Path) -> dict[str, Any]:
    """Load one declarative settings fragment from a ``.json`` or ``.toml`` file."""
    target = Path(path)
    suffix = target.suffix.lower()
    raw = target.read_bytes()
    if suffix == ".json":
        parsed = json.loads(raw.decode("utf-8"))
    elif suffix == ".toml":
        parsed = tomllib.loads(raw.decode("utf-8"))
    else:
        raise ValueError(f"Unsupported fragment file suffix {suffix!r}; expected .json or .toml.")
    if not isinstance(parsed, dict):
        raise ValueError(f"Fragment file {target} must contain an object/table.")
    return parsed


def load_fragments_from_dirs(dirs: Sequence[Path]) -> list[dict[str, Any]]:
    """Load every ``*.json`` / ``*.toml`` settings fragment from ``dirs`` in deterministic sorted order."""
    out: list[dict[str, Any]] = []
    for directory in dirs:
        base = Path(directory)
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if entry.is_file() and entry.suffix.lower() in _FRAGMENT_SUFFIXES:
                out.append(load_fragment_file(entry))
    return out


class SettingsReconciler:
    """Reconcile declarations against one Claude ``settings.json`` under its companion lock."""

    def __init__(
        self,
        path: Path | str,
        declarations: Sequence[SettingsDeclaration],
        *,
        rotate_dir: Path | str | None = None,
        replace: bool = False,
    ) -> None:
        owners = [decl.owner for decl in declarations]
        if len(set(owners)) != len(owners):
            raise ValueError("Settings declaration owners must be unique.")
        self._path = Path(path)
        self._declarations = tuple(declarations)
        self._rotate_dir = None if rotate_dir is None else Path(rotate_dir)
        self._replace = replace

    def inspect(self) -> list[dict[str, Any]]:
        """Read the file once without locks or writes and report each declaration."""
        data, _ = _read_settings(self._path)
        return [inspect_declaration(data, decl) for decl in self._declarations]

    def apply(self, *, check: bool = False) -> SettingsReport:
        """Install every declaration; ``check`` computes the outcome without writing."""
        return self._commit(uninstall=False, check=check)

    def remove(self, *, check: bool = False) -> SettingsReport:
        """Remove every declaration's owned entries; ``check`` computes without writing."""
        return self._commit(uninstall=True, check=check)

    def _commit(self, *, uninstall: bool, check: bool) -> SettingsReport:
        if check:
            return self._project(uninstall=uninstall, write=False)
        with file_lock(claude_settings_lock_path(self._path)):
            return self._project(uninstall=uninstall, write=True)

    def _project(self, *, uninstall: bool, write: bool) -> SettingsReport:
        data, raw = _read_settings(self._path)
        before = render_settings(data)
        owners_changed: list[str] = []
        stale: dict[str, tuple[str, ...]] = {}
        errors: dict[str, str] = {}
        for decl in self._declarations:
            trial = deepcopy(data)
            try:
                changed, stale_events = apply_declaration(trial, decl, replace=self._replace, uninstall=uninstall)
            except ValueError as exc:
                errors[decl.owner] = str(exc)
                continue
            if changed:
                data = trial
                owners_changed.append(decl.owner)
            if stale_events:
                stale[decl.owner] = tuple(stale_events)
        changed = render_settings(data) != before
        written = False
        if changed and write:
            save_settings(self._path, data, expected=raw, rotate_dir=self._rotate_dir, already_locked=True)
            written = True
        return SettingsReport(
            path=str(self._path),
            changed=changed,
            written=written,
            owners_changed=tuple(owners_changed),
            stale_events=stale,
            errors=errors,
        )


def sync_settings_fragment(
    fragment: Mapping[str, Any],
    *,
    path: Path | str | None = None,
    check: bool = False,
    uninstall: bool = False,
    env: Mapping[str, str] | None = None,
    bin_dir: Path | None = None,
    rotate_dir: Path | str | None = None,
    change_summary: Callable[[Path, bool, bool], str] | None = None,
) -> tuple[str, list[str]]:
    """Reconcile a single standalone settings fragment under lock; return ``(status, messages)``."""
    target = Path(path) if path is not None else settings_path(env)
    try:
        decl = compile_settings_fragment(fragment, bin_dir=bin_dir)
        reconciler = SettingsReconciler(target, (decl,), rotate_dir=rotate_dir)
        report = reconciler.remove(check=check) if uninstall else reconciler.apply(check=check)
    except (OSError, ValueError) as exc:
        return "failed", [f"cannot update {target}: {exc}"]
    if report.errors:
        return "failed", [f"cannot update {target}: {'; '.join(report.errors.values())}"]
    if not report.changed:
        return "ok", []
    if change_summary is not None:
        return "changed", [change_summary(target, check, uninstall)]
    verb = ("would remove" if check else "removed") if uninstall else ("would update" if check else "updated")
    return "changed", [f"{verb} {decl.owner} settings in {target}"]


# ── User-scope MCP registration engine ───────────────────────────────────


def check_mcp_argv_credentials(spec: Mapping[str, Any]) -> None:
    """Refuse plaintext secrets in MCP headers, env, args, or URLs; allow ``${VAR}`` references."""
    unknown = set(spec) - _ALLOWED_MCP_FIELDS
    if unknown:
        raise ValueError(f"Unsupported MCP declaration fields: {', '.join(sorted(unknown))}")
    for section in ("headers", "env"):
        binding = spec.get(section, {})
        if not isinstance(binding, dict):
            raise ValueError("MCP headers and environment must be mappings.")
        for name, value in binding.items():
            if (
                not isinstance(value, str)
                or (_SECRET_NAME.search(name) or _AUTH_VALUE.search(value))
                and not _ENV_REFERENCE.fullmatch(value)
            ):
                raise ValueError(_UNSAFE_ARGV)

    args = spec.get("args", [])
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        raise ValueError("MCP command arguments must be a list of strings.")
    for index, arg in enumerate(args):
        binding = next((match for match in _ARG_ASSIGNMENT.finditer(arg) if _SECRET_NAME.search(match[1])), None)
        if binding is not None:
            if not _ENV_REFERENCE.fullmatch(arg[binding.end(2):]):
                raise ValueError(_UNSAFE_ARGV)
        elif re.fullmatch(r"[\w.-]+:?", arg) and _SECRET_NAME.search(arg):
            if index + 1 >= len(args) or not _ENV_REFERENCE.fullmatch(args[index + 1]):
                raise ValueError(_UNSAFE_ARGV)
        elif _AUTH_VALUE.search(arg) and not _ENV_REFERENCE.fullmatch(arg):
            raise ValueError(_UNSAFE_ARGV)

    for value in [spec.get("url", ""), *args]:
        if not isinstance(value, str):
            raise ValueError("MCP URL must be a string.")
        if "://" not in value:
            continue
        try:
            url = urlsplit(value)
        except ValueError:
            raise ValueError("Invalid MCP URL.") from None
        if url.username is not None or any(
            _SECRET_NAME.search(key) and not _ENV_REFERENCE.fullmatch(item)
            for key, item in parse_qsl(url.query, keep_blank_values=True)
        ):
            raise ValueError(_UNSAFE_ARGV)


class _RegistryAdapter:
    name = "claude-user-mcp"

    def __init__(self, inspect_fn: Any, apply_fn: Any, verify_fn: Any) -> None:
        self.inspect = inspect_fn
        self.apply_action = apply_fn
        self.verify = verify_fn


class McpRegistryReconciler:
    """Observe Claude's user registry directly; use its native CLI for writes only."""

    def __init__(
        self,
        config_dir_path: Path | str | None,
        desired: Mapping[str, Mapping[str, Any]],
        *,
        managed_names: Sequence[str] = (),
        runner: Callable[[Sequence[str]], ProcessResult] | None = None,
        claude_bin: str = "claude",
        home: Path | str | None = None,
        timeout: float = CLI_TIMEOUT,
    ) -> None:
        self._explicit = config_dir_path is not None
        base = Path(config_dir_path) if config_dir_path is not None else Path(home or Path.home())
        self._config_dir = base.absolute()
        self._lock = claude_mcp_lock_path(
            config_dir=self._config_dir if self._explicit else None,
            home=None if self._explicit else self._config_dir,
        )
        self._timeout = timeout
        self._runner = runner or self._run_native
        self._bin = claude_bin
        self._managed = frozenset(managed_names)
        self._desired = {
            name: self._normalize(spec)
            for name, spec in json.loads(json.dumps(desired, allow_nan=False)).items()
        }
        if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) for name in self._desired.keys() | self._managed):
            raise ValueError("Invalid MCP server name.")
        self._engine = ReconcileEngine()

    def inspect(self) -> tuple[ResourceItem, ...]:
        """Read the user-scope configuration without probing MCP server health."""
        try:
            document = json.loads((self._config_dir / ".claude.json").read_bytes())
        except FileNotFoundError:
            return ()
        if not isinstance(document, dict) or not isinstance(servers := document.get("mcpServers", {}), dict):
            raise ValueError("Invalid Claude user MCP registry.")
        return tuple(
            ResourceItem(id=name, desired_state=self._normalize(spec), managed=name in self._managed)
            for name, spec in sorted(servers.items())
        )

    def plan(self) -> ReconcilePlan:
        """Compute the read-only reconciliation plan against ``.claude.json``."""
        adapter = _RegistryAdapter(self.inspect, self._apply_action, self._verify)
        return self._engine.plan(adapter, self._items())

    def apply(self, *, dry_run: bool = False) -> ApplyReport:
        """Apply (or dry-run) desired MCP registrations under lock with CLI verification and rollback."""
        if dry_run:
            observed = self.inspect()
            adapter = _RegistryAdapter(lambda: observed, self._apply_action, self._verify)
            desired = self._items()
            report = self._engine.apply(adapter, desired, dry_run=True)
            return report.model_copy(update={"verified": report.verified and self._verify(desired, observed=observed)})
        with file_lock(self._lock):
            observed = self.inspect()
            current = {item.id: item for item in observed}
            desired = self._items()
            added: set[str] = set()
            adapter = _RegistryAdapter(
                lambda: observed,
                partial(self._apply_action, current=current, added=added),
                partial(self._verify, added=added),
            )
            try:
                for action in self._engine.plan(adapter, desired).actions:
                    if action.op in {"add", "update"}:
                        check_mcp_argv_credentials(action.payload)
                        if action.op == "update":
                            check_mcp_argv_credentials(current[action.id].desired_state)
            except ValueError as exc:
                return ApplyReport(adapter_name=adapter.name, verified=False, errors=[str(exc)])
            return self._engine.apply(adapter, desired)

    @staticmethod
    def _normalize(spec: Any) -> dict[str, Any]:
        if not isinstance(spec, dict):
            raise ValueError("MCP server specification must be an object.")
        normalized = dict(spec)
        if "command" in spec and spec.get("type", "stdio") == "stdio":
            normalized.setdefault("args", [])
        return normalized

    def _items(self) -> list[ResourceItem]:
        return [ResourceItem(id=name, desired_state=deepcopy(spec)) for name, spec in self._desired.items()]

    def _verify(
        self,
        desired: Sequence[ResourceItem],
        *,
        observed: Sequence[ResourceItem] | None = None,
        added: set[str] | None = None,
    ) -> bool:
        by_name = {item.id: item for item in (self.inspect() if observed is None else observed)}
        return all(
            (live := by_name.get(item.id)) is not None
            and (live.managed or item.id in (added or ()))
            and live.desired_state == item.desired_state
            for item in desired
        )

    def remove(self) -> ApplyReport:
        """Remove every desired name that is registered and explicitly managed; verify absence."""
        errors: list[str] = []
        applied: list[PlanAction] = []
        with file_lock(self._lock):
            for item in self.inspect():
                if item.id not in self._desired or not item.managed:
                    continue
                try:
                    self._run("remove", item.id, "--scope", "user")
                    applied.append(PlanAction(op="remove", id=item.id, reason="managed removal"))
                except RuntimeError as exc:
                    errors.append(f"{item.id}: {exc}")
            remaining = {item.id for item in self.inspect()} & set(self._desired) & self._managed
        errors.extend(
            f"{name}: still registered"
            for name in sorted(remaining)
            if not any(err.startswith(f"{name}:") for err in errors)
        )
        return ApplyReport(adapter_name=_RegistryAdapter.name, applied=applied, verified=not errors, errors=errors)

    def _run_native(self, argv: Sequence[str]) -> ProcessResult:
        env = dict(os.environ)
        if self._explicit:
            env["CLAUDE_CONFIG_DIR"] = str(self._config_dir)
        else:
            env.pop("CLAUDE_CONFIG_DIR", None)
        return run_argv(argv, env=env, timeout=self._timeout)

    def _run(self, *args: str) -> None:
        result = self._runner([self._bin, "mcp", *args])
        if result.timed_out or result.returncode != 0:
            raise RuntimeError("Claude MCP command failed.")

    def _add(self, name: str, spec: dict[str, Any]) -> None:
        self._run("add-json", name, json.dumps(spec, allow_nan=False), "--scope", "user")

    def _apply_action(
        self,
        action: PlanAction,
        *,
        current: Mapping[str, ResourceItem],
        added: set[str],
    ) -> None:
        live = next((item for item in self.inspect() if item.id == action.id), None)
        if live != current.get(action.id):
            raise PermissionError("MCP registration changed since preflight.")
        if action.op == "add":
            self._add(action.id, action.payload)
            added.add(action.id)
            return
        if action.op != "update" or live is None or not live.managed:
            raise PermissionError("MCP action lacks explicit ownership.")
        try:
            self._run("remove", action.id, "--scope", "user")
            self._add(action.id, action.payload)
        except Exception:
            if not any(item.id == action.id for item in self.inspect()):
                try:
                    self._add(action.id, live.desired_state)
                except Exception:
                    raise RuntimeError("MCP update failed and the prior registration could not be restored.") from None
            raise


def load_mcp_owned_names(path: Path) -> set[str]:
    """Load the set of previously managed MCP server names from an ownership ledger."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return set()
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid MCP ownership ledger at {path}: expected JSON object.")
    names = parsed.get("managed", [])
    if not isinstance(names, list) or any(not isinstance(item, str) or not item for item in names):
        raise ValueError(f"Invalid MCP ownership ledger at {path}: 'managed' must be a list of strings.")
    return set(names)


def save_mcp_owned_names(path: Path, names: Sequence[str]) -> None:
    """Atomically write the MCP ownership ledger at mode 0600."""
    payload = (json.dumps({"managed": sorted(set(names))}, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    write_file_locked(path, payload, mode="atomic", file_mode=0o600)


def _strip_manifest_metadata(declared: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    cleaned: dict[str, dict[str, Any]] = {}
    for name, spec in declared.items():
        if not isinstance(spec, Mapping):
            raise ValueError(f"MCP server specification for {name!r} must be a mapping.")
        cleaned[str(name)] = {k: v for k, v in spec.items() if k != "purpose"}
    return cleaned


def reconcile_mcp_registry(
    desired: Mapping[str, Mapping[str, Any]],
    *,
    mode: str = "sync",
    config_dir_path: Path | str | None = None,
    home: Path | str | None = None,
    managed_names: Sequence[str] | None = None,
    ownership_path: Path | str | None = None,
    previously_managed: Sequence[str] | None = None,
    dry_run: bool = False,
    runner: Callable[[Sequence[str]], ProcessResult] | None = None,
    claude_bin: str = "claude",
    timeout: float = CLI_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Reconcile user-scope MCP servers for either ledger-tracked declarations or explicit managed sets.

    When ``ownership_path`` is supplied (or ``managed_names is None``), ownership is tracked in
    ``mcp-managed.json`` and previously owned names absent from ``desired`` are unregistered.
    When ``managed_names`` is supplied without ``ownership_path``, only the explicit ``desired``
    entries are installed/removed (no ledger writes).
    """
    source_env = os.environ if env is None else env
    resolved_config: Path | str | None = config_dir_path
    if resolved_config is None:
        env_cfg = (source_env.get("CLAUDE_CONFIG_DIR") or "").strip()
        resolved_config = env_cfg or None
    resolved_home: Path | str | None = home if home is not None else (source_env.get("HOME") or None)

    cleaned = _strip_manifest_metadata(desired)
    use_ledger = ownership_path is not None or managed_names is None
    ledger_path: Path | None = None
    persisted_owned: set[str] = set()
    if use_ledger:
        ledger_path = (
            Path(ownership_path).expanduser().absolute()
            if ownership_path is not None
            else claude_mcp_ownership_path(config_dir=resolved_config, env=source_env)
        )
        persisted_owned = load_mcp_owned_names(ledger_path)
        prior_owned = set(persisted_owned) | set(previously_managed or ())
        effective_desired = {} if mode == "uninstall" else cleaned
        to_remove = sorted(prior_owned - set(effective_desired))
        updatable = tuple(sorted(prior_owned))
    else:
        prior_owned = set(managed_names or ())
        effective_desired = {} if mode == "uninstall" else cleaned
        to_remove = sorted(cleaned) if mode == "uninstall" else []
        updatable = tuple(sorted(prior_owned))

    apply_reconciler = McpRegistryReconciler(
        resolved_config,
        effective_desired,
        managed_names=updatable,
        runner=runner,
        claude_bin=claude_bin,
        home=resolved_home,
        timeout=timeout,
    )
    observed_items = apply_reconciler.inspect()
    observed = {item.id: item.desired_state for item in observed_items}
    remove_present = [name for name in to_remove if name in observed and (use_ledger or name in prior_owned)]

    if dry_run:
        plan = apply_reconciler.plan() if effective_desired else ReconcilePlan(adapter_name=_RegistryAdapter.name, actions=[])
        pending_apply = [action.id for action in plan.actions if action.op in {"add", "update"}]
        blocked = [
            f"{action.id}: {action.reason}{_UNMANAGED_HINT}"
            for action in plan.actions
            if action.op == "noop" and action.reason == "existing resource is unmanaged"
        ]
        actions = [
            *[f"would register {name}" for name in pending_apply],
            *[f"would remove {name}" for name in remove_present],
        ]
        if blocked:
            return {
                "status": "failed",
                "actions": actions,
                "errors": blocked,
                "registered": [],
                "removed": [],
                "verified": False,
            }
        return {
            "status": "changed" if actions else "ok",
            "actions": actions,
            "errors": [],
            "registered": [],
            "removed": [],
            "verified": not actions,
        }

    errors: list[str] = []
    actions: list[str] = []
    registered: list[str] = []
    removed: list[str] = []

    if effective_desired:
        plan_before = apply_reconciler.plan()
        blocked_before = [
            f"{action.id}: {action.reason}{_UNMANAGED_HINT}"
            for action in plan_before.actions
            if action.op == "noop" and action.reason == "existing resource is unmanaged"
        ]
        planned_ids = [action.id for action in plan_before.actions if action.op in {"add", "update"}]
        apply_report = apply_reconciler.apply(dry_run=False)
        if blocked_before:
            errors.extend(blocked_before)
        if apply_report.errors:
            errors.extend(apply_report.errors)
        elif not apply_report.verified and not blocked_before:
            errors.append("MCP registration not verified")
        elif not errors and planned_ids:
            registered.extend(planned_ids)
            actions.extend(f"registered {name}" for name in planned_ids)

    still_owned: set[str] = set()
    if effective_desired and not errors:
        still_owned.update(effective_desired)
    else:
        still_owned.update(prior_owned & set(effective_desired))

    if remove_present:
        remove_specs = {name: observed[name] for name in remove_present}
        remove_reconciler = McpRegistryReconciler(
            resolved_config,
            remove_specs,
            managed_names=tuple(remove_present),
            runner=runner,
            claude_bin=claude_bin,
            home=resolved_home,
            timeout=timeout,
        )
        remove_report = remove_reconciler.remove()
        after_remove = {item.id for item in remove_reconciler.inspect()}
        for name in remove_present:
            if name not in after_remove:
                removed.append(name)
                actions.append(f"removed {name}")
            else:
                still_owned.add(name)
        if remove_report.errors or not remove_report.verified:
            errors.extend(remove_report.errors or ["MCP removal not verified"])

    if use_ledger and ledger_path is not None:
        if still_owned != persisted_owned or (still_owned and not ledger_path.exists()):
            save_mcp_owned_names(ledger_path, sorted(still_owned))

    if errors:
        return {
            "status": "failed",
            "actions": actions,
            "errors": errors,
            "registered": registered,
            "removed": removed,
            "verified": False,
        }
    return {
        "status": "changed" if actions else "ok",
        "actions": actions,
        "errors": [],
        "registered": registered,
        "removed": removed,
        "verified": True,
    }


__all__ = [
    "CLAUDE_MCP_OWNERSHIP_FILENAME",
    "CLI_TIMEOUT",
    "McpRegistryReconciler",
    "OutsideKeysError",
    "PERMISSION_LISTS",
    "PermissionRules",
    "ROTATE_KEEP",
    "SettingsDeclaration",
    "SettingsReconciler",
    "SettingsReport",
    "ValueRule",
    "apply_declaration",
    "assert_value",
    "check_mcp_argv_credentials",
    "compile_settings_fragment",
    "config_dir",
    "falsy_string",
    "inspect_declaration",
    "inspect_hooks",
    "inspect_permissions",
    "integer_at_least",
    "load_fragment_file",
    "load_fragments_from_dirs",
    "load_mcp_owned_names",
    "load_settings",
    "merge_hooks",
    "merge_permissions",
    "reconcile_mcp_registry",
    "render_settings",
    "save_mcp_owned_names",
    "save_settings",
    "settings_path",
    "split_hook_entries",
    "sync_settings_fragment",
    "truthy_string",
]
