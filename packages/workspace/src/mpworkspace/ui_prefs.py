"""User workspace UI layout preferences schema, validation, and atomic YAML persistence."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import hashlib
from pathlib import Path
from typing import Any

import yaml

from mpcore.fs import file_lock, write_file_locked

MAIN_PANES: tuple[str, ...] = ("files", "term", "explain", "preview")
POP_PANES: tuple[str, ...] = ("files", "preview")
BOTH_PANES: tuple[str, ...] = ("original", "translation")
SYS_SHELL_DOCKS: tuple[str, ...] = ("bottom", "right", "left")
SYS_SHELL_SIDES: tuple[str, ...] = ("right", "left")

_TOP_LEVEL_KEYS = frozenset({"schema_version", "layout"})
_LAYOUT_KEYS = frozenset({
    "main_order",
    "pop_order",
    "both_order",
    "mobile_tab_order",
    "sys_shell_dock",
    "sys_shell_side",
    "default_open",
})
_DEFAULT_OPEN_KEYS = ("files", "explain", "preview", "pop_files")
_DEFAULT_OPEN_KEY_SET = frozenset(_DEFAULT_OPEN_KEYS)

_YAML_HEADER = "# Workspace UI layout preferences (managed by claude-workspace; safe to edit or commit).\n"

DEFAULT_UI_PREFS: dict[str, Any] = {
    "schema_version": 1,
    "layout": {
        "main_order": ["files", "term", "explain", "preview"],
        "pop_order": ["files", "preview"],
        "both_order": ["original", "translation"],
        "mobile_tab_order": "follow",
        "sys_shell_dock": "bottom",
        "sys_shell_side": "right",
        "default_open": {
            "files": True,
            "explain": False,
            "preview": True,
            "pop_files": True,
        },
    },
}


class UiPrefsConflictError(Exception):
    """Raised when saving UI preferences with a stale revision token."""

    def __init__(
        self,
        prefs: dict[str, Any],
        rev: str,
        message: str = "UI preferences changed concurrently.",
    ) -> None:
        super().__init__(message)
        self.prefs = prefs
        self.rev = rev


def _normalize_permutation(
    value: Any,
    allowed: tuple[str, ...],
    field_name: str,
    *,
    strict: bool,
) -> list[str]:
    if (
        isinstance(value, (list, tuple))
        and len(value) == len(allowed)
        and all(isinstance(item, str) for item in value)
        and set(value) == set(allowed)
    ):
        return list(value)
    if strict:
        raise ValueError(f"{field_name} must be an exact permutation of {list(allowed)}.")
    return list(allowed)


def _normalize_mobile_tab_order(value: Any, *, strict: bool) -> str | list[str]:
    if value == "follow":
        return "follow"
    if (
        isinstance(value, (list, tuple))
        and len(value) == len(MAIN_PANES)
        and all(isinstance(item, str) for item in value)
        and set(value) == set(MAIN_PANES)
    ):
        return list(value)
    if strict:
        raise ValueError(f"mobile_tab_order must be 'follow' or an exact permutation of {list(MAIN_PANES)}.")
    return "follow"


def _normalize_default_open(raw_open: Any, *, strict: bool) -> dict[str, bool]:
    defaults: dict[str, bool] = dict(DEFAULT_UI_PREFS["layout"]["default_open"])
    if not isinstance(raw_open, Mapping):
        if strict:
            raise ValueError("default_open must be a mapping.")
        return defaults
    if strict:
        unknown = sorted(str(k) for k in raw_open.keys() if k not in _DEFAULT_OPEN_KEY_SET)
        if unknown:
            raise ValueError(f"Unknown default_open keys: {', '.join(unknown)}.")
    result = dict(defaults)
    for key in _DEFAULT_OPEN_KEYS:
        if key not in raw_open:
            continue
        val = raw_open[key]
        if isinstance(val, bool):
            result[key] = val
        elif strict:
            raise ValueError(f"default_open.{key} must be a boolean.")
    return result


def normalize_ui_prefs(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """Validate and normalize workspace UI layout preferences.

    With ``strict=True``, rejects invalid types, permutations, schema versions, or unknown keys
    with ``ValueError``. With ``strict=False``, recovers malformed or missing fields to defaults
    while preserving valid fields so disk reads never break workspace startup.
    """
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError("UI preferences must be a mapping.")
        return deepcopy(DEFAULT_UI_PREFS)

    if strict:
        unknown_top = sorted(str(k) for k in raw.keys() if k not in _TOP_LEVEL_KEYS)
        if unknown_top:
            raise ValueError(f"Unknown UI preference keys: {', '.join(unknown_top)}.")

    if "schema_version" in raw:
        sv = raw["schema_version"]
        if isinstance(sv, bool) or sv != 1:
            if strict:
                raise ValueError("schema_version must be 1.")

    layout_default = deepcopy(DEFAULT_UI_PREFS["layout"])
    if "layout" not in raw:
        return {"schema_version": 1, "layout": layout_default}

    raw_layout = raw["layout"]
    if not isinstance(raw_layout, Mapping):
        if strict:
            raise ValueError("layout must be a mapping.")
        return {"schema_version": 1, "layout": layout_default}

    if strict:
        unknown_layout = sorted(str(k) for k in raw_layout.keys() if k not in _LAYOUT_KEYS)
        if unknown_layout:
            raise ValueError(f"Unknown layout keys: {', '.join(unknown_layout)}.")

    main_order = (
        _normalize_permutation(raw_layout["main_order"], MAIN_PANES, "main_order", strict=strict)
        if "main_order" in raw_layout
        else list(MAIN_PANES)
    )
    pop_order = (
        _normalize_permutation(raw_layout["pop_order"], POP_PANES, "pop_order", strict=strict)
        if "pop_order" in raw_layout
        else list(POP_PANES)
    )
    both_order = (
        _normalize_permutation(raw_layout["both_order"], BOTH_PANES, "both_order", strict=strict)
        if "both_order" in raw_layout
        else list(BOTH_PANES)
    )
    mobile_tab_order = (
        _normalize_mobile_tab_order(raw_layout["mobile_tab_order"], strict=strict)
        if "mobile_tab_order" in raw_layout
        else "follow"
    )
    sys_shell_dock = "bottom"
    if "sys_shell_dock" in raw_layout:
        dock_val = raw_layout["sys_shell_dock"]
        if isinstance(dock_val, str) and dock_val in SYS_SHELL_DOCKS:
            sys_shell_dock = dock_val
        elif strict:
            raise ValueError(f"sys_shell_dock must be one of {list(SYS_SHELL_DOCKS)}.")
    sys_shell_side = "right"
    if "sys_shell_side" in raw_layout:
        side_val = raw_layout["sys_shell_side"]
        if isinstance(side_val, str) and side_val in SYS_SHELL_SIDES:
            sys_shell_side = side_val
        elif strict:
            raise ValueError(f"sys_shell_side must be one of {list(SYS_SHELL_SIDES)}.")
    default_open = (
        _normalize_default_open(raw_layout["default_open"], strict=strict)
        if "default_open" in raw_layout
        else dict(DEFAULT_UI_PREFS["layout"]["default_open"])
    )

    return {
        "schema_version": 1,
        "layout": {
            "main_order": main_order,
            "pop_order": pop_order,
            "both_order": both_order,
            "mobile_tab_order": mobile_tab_order,
            "sys_shell_dock": sys_shell_dock,
            "sys_shell_side": sys_shell_side,
            "default_open": default_open,
        },
    }


def _rev_for_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


class UiPrefsStore:
    """Atomic, flock-serialized YAML persistence store for workspace UI preferences."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @property
    def file_label(self) -> str:
        """Basename exposed over HTTP; never leaks absolute host directory paths."""
        return self.path.name

    def _lock_path(self) -> Path:
        return self.path.parent / f".{self.path.name}.lock"

    def _read_unlocked(self) -> tuple[dict[str, Any], str]:
        try:
            raw_bytes = self.path.read_bytes()
        except FileNotFoundError:
            return deepcopy(DEFAULT_UI_PREFS), "default"
        rev = _rev_for_bytes(raw_bytes)
        try:
            parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError):
            return deepcopy(DEFAULT_UI_PREFS), rev
        return normalize_ui_prefs(parsed, strict=False), rev

    def load(self) -> tuple[dict[str, Any], str]:
        """Load UI preferences without creating the file when absent."""
        return self._read_unlocked()

    def save(
        self,
        raw_prefs: Any,
        *,
        expected_rev: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Validate and atomically save UI preferences with optional optimistic concurrency check."""
        with file_lock(self._lock_path()):
            current_prefs, current_rev = self._read_unlocked()
            if expected_rev is not None and expected_rev != current_rev:
                raise UiPrefsConflictError(current_prefs, current_rev)
            normalized = normalize_ui_prefs(raw_prefs, strict=True)
            body = yaml.safe_dump(normalized, sort_keys=False, allow_unicode=True)
            payload_bytes = (_YAML_HEADER + body).encode("utf-8")
            write_file_locked(self.path, payload_bytes, mode="atomic", already_locked=True)
            return normalized, _rev_for_bytes(payload_bytes)
