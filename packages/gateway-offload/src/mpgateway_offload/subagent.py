"""Deterministic subagent tier routing driven by the parent session's observed main route.

The policy document (``subagent-policy.json``) maps the tier the parent session runs
on to the route its subagents may use. ``SessionMainStore`` remembers, per hashed
session key, the last main-loop route observed so subagent requests from the same
session are capped at (or follow) the parent's tier, across gateway restarts.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, field_validator

_ROUTE_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_CTX_SUFFIX_RE = re.compile(r"\[[^\[\]]*\]$")

ACTIONS = ("followed", "capped", "capped_explicit", "unknown_main_fallback", "unchanged", "disabled",
           "skipped_missing_route")

DEFAULT_SUBAGENT_POLICY: dict[str, Any] = {
    "version": 1,
    "enabled": True,
    "mode": "follow_main",
    "subagent_pool_routes": ["subagent", "subagent-high"],
    "route_by_main": {
        "high-reasoning": "subagent-high",
        "reasoning": "subagent",
        "general-strong": "general-strong",
        "general-fast": "general-fast",
    },
    "fallback_when_main_unknown": "subagent",
    "cap_explicit_model": True,
    "tier_order": ["general-fast", "general-strong", "reasoning", "high-reasoning"],
}


def _route_name(value: str) -> str:
    stripped = value.strip()
    if not _ROUTE_NAME_RE.fullmatch(stripped):
        raise ValueError("invalid route name")
    return stripped


RouteName = Annotated[str, AfterValidator(_route_name)]


def _unique_routes(values: list[str]) -> list[str]:
    if not values:
        raise ValueError("route list must be nonempty")
    if len(set(values)) != len(values):
        raise ValueError("route list contains a duplicate route")
    return values


class SubagentPolicySpec(BaseModel):
    """Validated ``subagent-policy.json``; omitted keys take the documented defaults."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, populate_by_name=True, frozen=True)

    comment: str | None = Field(default=None, alias="_comment")
    version: Literal[1] = 1
    enabled: StrictBool = True
    mode: Literal["follow_main", "cap_only", "off"] = "follow_main"
    subagent_pool_routes: list[RouteName] = Field(
        default_factory=lambda: list(DEFAULT_SUBAGENT_POLICY["subagent_pool_routes"]))
    route_by_main: dict[RouteName, RouteName] = Field(
        default_factory=lambda: dict(DEFAULT_SUBAGENT_POLICY["route_by_main"]))
    fallback_when_main_unknown: RouteName = "subagent"
    cap_explicit_model: StrictBool = True
    tier_order: list[RouteName] = Field(default_factory=lambda: list(DEFAULT_SUBAGENT_POLICY["tier_order"]))

    @field_validator("comment", mode="before")
    @classmethod
    def _comment_is_text(cls, value: Any) -> Any:
        if not isinstance(value, str):
            raise ValueError("_comment must be a string")
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _strict_version(cls, value: Any) -> Any:
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError("version must be the integer 1")
        return value

    @field_validator("subagent_pool_routes", "tier_order")
    @classmethod
    def _validate_route_list(cls, values: list[str]) -> list[str]:
        return _unique_routes(values)

    @field_validator("route_by_main")
    @classmethod
    def _validate_route_map(cls, values: dict[str, str]) -> dict[str, str]:
        if not values:
            raise ValueError("route_by_main must be a nonempty object")
        return values

    def to_config(self) -> dict[str, Any]:
        """The normalized policy dictionary (defaults filled, ``_comment`` dropped)."""
        return self.model_dump(exclude={"comment"})


def validate_subagent_policy(doc: Any) -> dict[str, Any]:
    """Validate a raw policy document and return its normalized dictionary."""
    return SubagentPolicySpec.model_validate(doc).to_config()


def strip_context_suffix(name: str | None) -> str:
    """Drop a trailing context-window suffix such as ``[1M]`` from a route name."""
    return _CTX_SUFFIX_RE.sub("", (name or "").strip())


def _cfg(policy: SubagentPolicySpec | Mapping[str, Any]) -> Mapping[str, Any]:
    return policy.to_config() if isinstance(policy, SubagentPolicySpec) else policy


def tier_rank(policy: SubagentPolicySpec | Mapping[str, Any], route_name: str) -> int | None:
    """Rank a route by ``tier_order``; pool targets inherit the highest main tier mapped to them."""
    cfg = _cfg(policy)
    name = strip_context_suffix(route_name)
    rank_by_tier = {route: index for index, route in enumerate(cfg.get("tier_order") or [])}
    if name in rank_by_tier:
        return rank_by_tier[name]
    inferred: int | None = None
    for main_route, target in (cfg.get("route_by_main") or {}).items():
        if target == name and main_route in rank_by_tier:
            rank = rank_by_tier[main_route]
            if inferred is None or rank > inferred:
                inferred = rank
    return inferred


def resolve(
    policy: SubagentPolicySpec | Mapping[str, Any],
    requested_model: str,
    *,
    parent_main: str | None,
    available_routes: Collection[str] | None = None,
) -> tuple[str, str]:
    """Resolve the route for one ``request_class=subagent`` call as ``(target_route, action)``.

    ``action`` is one of ``ACTIONS``. The requested name is returned unchanged (with its
    context suffix) unless the policy maps it to a different, configured route.
    """
    cfg = _cfg(policy)
    requested = strip_context_suffix(requested_model)
    if not cfg.get("enabled", True) or cfg.get("mode") == "off":
        return requested_model, "disabled"

    def exists(name: str) -> bool:
        return available_routes is None or name in available_routes

    mode = cfg.get("mode", "follow_main")
    pool_routes = set(cfg.get("subagent_pool_routes") or ())
    route_map = cfg.get("route_by_main") or {}
    fallback = str(cfg.get("fallback_when_main_unknown") or "")
    main = strip_context_suffix(parent_main) if parent_main else None

    if requested in pool_routes:
        if main and main in route_map:
            mapped = route_map[main]
            if mode == "follow_main":
                if mapped == requested:
                    return requested_model, "unchanged"
                if not exists(mapped):
                    return requested_model, "skipped_missing_route"
                return mapped, "followed"
            requested_rank, mapped_rank = tier_rank(cfg, requested), tier_rank(cfg, mapped)
            if requested_rank is not None and mapped_rank is not None and requested_rank > mapped_rank:
                if not exists(mapped):
                    return requested_model, "skipped_missing_route"
                return mapped, "capped"
            return requested_model, "unchanged"
        if fallback:
            if mode == "follow_main":
                if fallback == requested:
                    return requested_model, "unchanged"
                if not exists(fallback):
                    return requested_model, "skipped_missing_route"
                return fallback, "unknown_main_fallback"
            requested_rank, fallback_rank = tier_rank(cfg, requested), tier_rank(cfg, fallback)
            if requested_rank is not None and fallback_rank is not None and requested_rank > fallback_rank:
                if not exists(fallback):
                    return requested_model, "skipped_missing_route"
                return fallback, "unknown_main_fallback"
        return requested_model, "unchanged"

    if cfg.get("cap_explicit_model", True) and main:
        requested_rank, main_rank = tier_rank(cfg, requested), tier_rank(cfg, main)
        if requested_rank is not None and main_rank is not None and requested_rank > main_rank:
            if not exists(main):
                return requested_model, "skipped_missing_route"
            return main, "capped_explicit"
    return requested_model, "unchanged"


class StateWriter(Protocol):
    """Coalescing persistence used by ``SessionMainStore`` (``mpgateway.state.CoalescingJsonWriter``)."""

    def changed(self, *, strict: bool = False) -> int: ...

    def start(self) -> bool: ...

    def stop(self, timeout: float = 3.0) -> bool: ...

    def status(self) -> dict[str, Any]: ...


class SessionMainStore:
    """Thread-safe ``session_key -> main route`` tracker persisted as ``{"version": 1, "sessions": ...}``."""

    MAX_SESSIONS = 512
    TTL_SECONDS = 7 * 86400

    def __init__(self, path: Path | str | None = None, *,
                 writer_factory: Callable[[Path, Callable[[], Any]], StateWriter] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._counts: dict[str, int] = {action: 0 for action in ACTIONS}
        self._writer = (writer_factory(self.path, self._snapshot)
                        if self.path is not None and writer_factory is not None else None)
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return
        raw = doc.get("sessions") if isinstance(doc, dict) else None
        if not isinstance(raw, dict):
            return
        now = self._clock()
        cutoff = now - self.TTL_SECONDS
        with self._lock:
            for key, value in raw.items():
                if not isinstance(key, str) or not isinstance(value, dict):
                    continue
                route, stamp = value.get("route"), value.get("ts")
                if (isinstance(route, str) and route and isinstance(stamp, (int, float))
                        and not isinstance(stamp, bool) and stamp >= cutoff):
                    self._entries[key] = {"route": route, "ts": float(stamp)}
            self._prune_locked(now)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.TTL_SECONDS
        for key in [k for k, v in self._entries.items() if float(v.get("ts") or 0) < cutoff]:
            del self._entries[key]
        if len(self._entries) > self.MAX_SESSIONS:
            oldest = sorted(self._entries.items(), key=lambda item: float(item[1].get("ts") or 0))
            for key, _ in oldest[: len(self._entries) - self.MAX_SESSIONS]:
                del self._entries[key]

    def _snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._prune_locked(self._clock())
            return {"version": 1, "sessions": copy.deepcopy(self._entries)}

    def start(self) -> bool:
        """Start background persistence (no-op without a writer)."""
        return self._writer.start() if self._writer is not None else False

    def stop(self, timeout: float = 3.0) -> bool:
        """Flush and stop background persistence."""
        return self._writer.stop(timeout) if self._writer is not None else True

    def persistence_status(self) -> dict[str, Any]:
        """Writer mode, pending flag and last error."""
        if self._writer is None:
            return {"persisted": False, "running": False, "pending": False}
        return self._writer.status()

    def observe_main(self, session_key: str | None, model_name: str | None,
                     policy: SubagentPolicySpec | Mapping[str, Any]) -> bool:
        """Record the session's main route when it names a known tier; True when recorded."""
        if not session_key or not model_name:
            return False
        cfg = _cfg(policy)
        clean = strip_context_suffix(model_name)
        if clean not in set(cfg.get("route_by_main") or ()) | set(cfg.get("tier_order") or ()):
            return False
        now = self._clock()
        with self._lock:
            previous = self._entries.get(session_key)
            changed = not previous or previous.get("route") != clean
            self._entries[session_key] = {"route": clean, "ts": now}
            self._prune_locked(now)
        if changed and self._writer is not None:
            self._writer.changed()
        return True

    def get_main(self, session_key: str | None) -> str | None:
        """The last observed main route of a session, or ``None`` when unknown or expired."""
        if not session_key:
            return None
        now = self._clock()
        with self._lock:
            entry = self._entries.get(session_key)
            if not entry:
                return None
            if now - float(entry.get("ts") or 0) > self.TTL_SECONDS:
                del self._entries[session_key]
                return None
            return str(entry.get("route") or "") or None

    def note(self, action: str) -> None:
        """Count one resolver action."""
        with self._lock:
            self._counts[action] = self._counts.get(action, 0) + 1

    def status(self) -> dict[str, Any]:
        """Tracked session count, sessions per main route, and action counters."""
        with self._lock:
            self._prune_locked(self._clock())
            by_main: dict[str, int] = {}
            for value in self._entries.values():
                route = str(value.get("route") or "")
                by_main[route] = by_main.get(route, 0) + 1
            return {"sessions": len(self._entries), "by_main": by_main, "counts": dict(self._counts)}
