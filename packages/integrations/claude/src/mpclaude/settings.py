"""Claude Code `settings.json` ownership: marker-claimed hooks, value assertions and permission rules.

A declaration owns three kinds of entries and nothing else:

* hook commands, claimed by a marker substring in the command (current and retired markers),
  so an outdated copy of the same hook is replaced instead of duplicated;
* keyed values such as ``env.DISABLE_AUTOUPDATER`` or ``worktree.bgIsolation``, asserted with an
  acceptance predicate; an explicit conflicting value is a human decision and is only replaced
  with ``replace=True``;
* permission rule strings in ``permissions.allow|ask|deny``, owned by exact membership.

Writes hold the companion file lock, verify that the bytes read are still on disk, keep a ``.bak``
copy plus rotated timestamped copies, and replace the file atomically. Rendering is fixed
(``indent=2``, non-ASCII preserved, trailing newline) so a no-op write is byte-identical.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mpcore.fs import DigestMismatchError, file_lock, sha256_hex, write_file_locked
from mpcore.plugin_manifest import claude_settings_lock_path, preserve_or_tighten_mode

ROTATE_KEEP = 20
PERMISSION_LISTS = ("allow", "ask", "deny")


class OutsideKeysError(ValueError):
    """A declared value collides with an explicit value the owner may not replace."""

    def __init__(self, outside_keys: Sequence[str]) -> None:
        self.outside_keys = tuple(sorted(set(outside_keys)))
        super().__init__("Settings contain explicit values that differ from the declaration: "
                         + ", ".join(self.outside_keys))


def config_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return Claude Code's configuration home: ``$CLAUDE_CONFIG_DIR`` or ``~/.claude``."""
    source = os.environ if env is None else env
    configured = (source.get("CLAUDE_CONFIG_DIR") or "").strip()
    home = Path(source.get("HOME") or Path.home())
    return Path(configured).expanduser() if configured else home / ".claude"


def settings_path(env: Mapping[str, str] | None = None) -> Path:
    """Return the user-scope ``settings.json`` path under :func:`config_dir`."""
    return config_dir(env) / "settings.json"


def load_settings(path: Path | str) -> dict[str, Any]:
    """Read settings; a missing file is ``{}``; unparsable or non-object content raises ValueError."""
    data, _ = _read(Path(path))
    return data


def render_settings(data: Mapping[str, Any]) -> bytes:
    """Return the canonical on-disk bytes for a settings document."""
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _read(path: Path) -> tuple[dict[str, Any], bytes | None]:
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


def _rotate(path: Path, rotate_dir: Path, keep: int) -> None:
    rotate_dir.mkdir(parents=True, exist_ok=True)
    millis = int(time.time() * 1000)
    sequences = [item.stem.rpartition("-")[2] for item in rotate_dir.glob(f"{millis}-*.json")]
    number = max((int(seq) for seq in sequences if seq.isdigit()), default=-1) + 1
    shutil.copy2(path, rotate_dir / f"{millis}-{number:03d}.json")
    copies = sorted(rotate_dir.glob("*.json"))
    for stale in copies[:-keep] if keep > 0 else copies:
        stale.unlink()


def save_settings(
    path: Path | str, data: Mapping[str, Any], *, expected: bytes | None,
    rotate_dir: Path | str | None = None, keep: int = ROTATE_KEEP, already_locked: bool = False,
) -> None:
    """Back up the current file and atomically write ``data`` if the disk still holds ``expected``.

    ``expected`` is the exact byte content the caller read (``None`` when the file was absent);
    a concurrent writer makes the write fail with ``DigestMismatchError`` instead of being lost.
    """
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
                _rotate(target, Path(rotate_dir), keep)
        write_file_locked(
            target, render_settings(data), mode="atomic",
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
    return (isinstance(inner, dict) and inner.get("type") == "command"
            and any(marker in (inner.get("command") or "") for marker in markers))


def split_hook_entries(entries: Sequence[Any], markers: Sequence[str]) -> tuple[list[Any], list[dict[str, Any]]]:
    """Split one event's entries into (foreign entries, our entries) by command marker.

    Mixed groups keep their foreign inner hooks; our inner hooks are returned as
    ``{"matcher": ..., "hooks": [...]}`` groups. Input entries are not mutated.
    """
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
    data: dict[str, Any], wants: Mapping[str, Mapping[str, Any]], markers: Sequence[str], *,
    uninstall: bool = False,
) -> tuple[bool, bool, list[str]]:
    """Reconcile our hook entries in place; return (changed, found_any, stale_events).

    An event whose entries already equal ``[want]`` is left byte-identical. Our entry is
    inserted first so it runs before foreign hooks of the same event.
    """
    if not markers or any(not isinstance(marker, str) or not marker for marker in markers):
        raise ValueError("Hook markers must be nonempty strings.")
    hooks = data.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise ValueError("settings.hooks must be an object.")
    hooks = dict(hooks or {})
    changed, found_any, stale = False, False, []
    for event, want in wants.items():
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
    # Sweep retired events still holding our markers (for example a hook migrated to a new event
    # name) while leaving foreign hooks on those events untouched.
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
    data: Mapping[str, Any], wants: Mapping[str, Mapping[str, Any]], markers: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Read-only per-event state using the same predicate as :func:`merge_hooks`."""
    hooks = data.get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for event, want in wants.items():
        kept, mine = split_hook_entries(_event_entries(hooks, event), markers)
        out[event] = {
            "on": mine == [want], "stale": bool(mine) and mine != [want], "foreign": len(kept),
            "want": deepcopy(dict(want)), "actual": mine[0] if mine else None,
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
        return (self.accepts or _equals(self.want))(value)

    @property
    def dotted(self) -> str:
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


def assert_value(data: dict[str, Any], rule: ValueRule, *, replace: bool = False,
                 uninstall: bool = False) -> bool:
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


# ── Declarations and reconciliation ──────────────────────────────────────

@dataclass(frozen=True)
class SettingsDeclaration:
    """One owner's hooks, values and permission rules plus the display metadata for status views."""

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


def apply_declaration(data: dict[str, Any], decl: SettingsDeclaration, *, replace: bool = False,
                      uninstall: bool = False) -> tuple[bool, list[str]]:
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
    return {"owner": decl.owner, "title": decl.title, "on": on, "hooks": hooks,
            "values": values, "permissions": perms}


class SettingsReconciler:
    """Reconcile declarations against one settings file under its companion lock."""

    def __init__(self, path: Path | str, declarations: Sequence[SettingsDeclaration], *,
                 rotate_dir: Path | str | None = None, replace: bool = False) -> None:
        owners = [decl.owner for decl in declarations]
        if len(set(owners)) != len(owners):
            raise ValueError("Settings declaration owners must be unique.")
        self._path = Path(path)
        self._declarations = tuple(declarations)
        self._rotate_dir = None if rotate_dir is None else Path(rotate_dir)
        self._replace = replace

    def inspect(self) -> list[dict[str, Any]]:
        """Read the file once without locks or writes and report each declaration."""
        data, _ = _read(self._path)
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
        data, raw = _read(self._path)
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
        return SettingsReport(path=str(self._path), changed=changed, written=written,
                              owners_changed=tuple(owners_changed), stale_events=stale, errors=errors)
