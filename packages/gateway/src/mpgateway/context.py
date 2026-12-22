"""Context windows, proactive compaction, and the per-session compaction ledger.

Claude Code compacts only when the backend answers HTTP 400 JSON
``prompt is too long: N tokens > M maximum`` (never for an SSE error event), and it
does not compact proactively for 1M-context aliases. The gateway therefore:

1. remembers per session (hashed key) the highest observed input tokens of main-loop
   requests and answers the next main request with that 400 once the trigger is
   reached (``proactive``);
2. answers ``too long`` when every candidate rejected the request for context, or when
   other failures were mixed in but an upstream stated the request exceeds the window
   the client itself asked for (``too_long_despite_other_failures``);
3. skips a candidate before sending only when an operator wrote an input budget for it
   (``model-context-overrides.json``) and the request provably exceeds it; no override
   means pass-through.

Only token counts, request byte sizes, timestamps and hashed session keys are stored.
"""

from __future__ import annotations

import collections
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from mpcore.resource import (
    ManifestError,
    ProjectedSnapshot,
    ProjectedSnapshotLoader,
    ResourceRevision,
    ResourceSpec,
)
from pydantic import BaseModel, RootModel, field_validator

from .shaping import has_media
from .state import CoalescingJsonWriter, read_json_document

TRIGGER_MIN = 50_000
TRIGGER_MAX = 2_000_000
COMPACTION_DEFAULTS: dict[str, Any] = {
    "proactive": {"enabled": True, "trigger_tokens": 900_000},
    "too_long_despite_other_failures": True,
    "recovery": {"enabled": True, "max_calls": 8, "timeout_seconds": 540},
    "routes": {},
}
CONTEXT_1M_BETA = "context-1m"
WINDOW_1M = 1_000_000
WINDOW_DEFAULT = 200_000
SHRUNK_RATIO = 0.9
REASK_GROWTH_TOKENS = 50_000
REASK_GROWTH_RATIO = 1.1
LEDGER_VERSION = "compaction-ledger-v1"
_PERSISTED_COUNTS = ("asked", "compaction_seen", "rearmed", "shrunk", "observed", "recorded", "already_asked")
_RECENT_KINDS = ("asked", "compaction_seen")
_OVERRIDE_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._/-]*$")
_OVERRIDE_FIELDS = frozenset({"input_budget", "note", "source", "at"})
MAX_BUDGET = 100_000_000
_NOTE_MAX = 2000
_SUFFIX = re.compile(r"\([^()]*\)$")


class PolicyInvalid(ValueError):
    """A compaction or context-override document violates its schema."""


def _trigger(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not TRIGGER_MIN <= value <= TRIGGER_MAX:
        raise PolicyInvalid(f"{where}_trigger_tokens_out_of_range")
    return value


def _flag(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise PolicyInvalid(f"{where}_not_a_boolean")
    return value


def validate_compaction(doc: Any) -> dict[str, Any]:
    """Validate ``compaction.json`` and fill defaults; unknown sections or fields are rejected."""
    if not isinstance(doc, Mapping):
        raise PolicyInvalid("compaction_not_an_object")
    if set(doc) - {"proactive", "too_long_despite_other_failures", "recovery", "routes", "_comment"}:
        raise PolicyInvalid("compaction_unknown_section")
    out: dict[str, Any] = {
        "proactive": dict(COMPACTION_DEFAULTS["proactive"]),
        "too_long_despite_other_failures": COMPACTION_DEFAULTS["too_long_despite_other_failures"],
        "recovery": dict(COMPACTION_DEFAULTS["recovery"]),
        "routes": {},
    }
    proactive = doc.get("proactive", {})
    if not isinstance(proactive, Mapping) or set(proactive) - {"enabled", "trigger_tokens"}:
        raise PolicyInvalid("proactive_malformed")
    if "enabled" in proactive:
        out["proactive"]["enabled"] = _flag(proactive["enabled"], "proactive_enabled")
    if "trigger_tokens" in proactive:
        out["proactive"]["trigger_tokens"] = _trigger(proactive["trigger_tokens"], "proactive")
    if "too_long_despite_other_failures" in doc:
        out["too_long_despite_other_failures"] = _flag(
            doc["too_long_despite_other_failures"], "too_long_despite_other_failures")
    recovery = doc.get("recovery", {})
    if not isinstance(recovery, Mapping) or set(recovery) - set(COMPACTION_DEFAULTS["recovery"]):
        raise PolicyInvalid("recovery_malformed")
    if "enabled" in recovery:
        out["recovery"]["enabled"] = _flag(recovery["enabled"], "recovery_enabled")
    for key, low, high in (("max_calls", 2, 32), ("timeout_seconds", 10, 1800)):
        value = recovery.get(key, out["recovery"][key])
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise PolicyInvalid(f"recovery_{key}_out_of_range")
        out["recovery"][key] = value
    routes = doc.get("routes", {})
    if not isinstance(routes, Mapping):
        raise PolicyInvalid("routes_not_an_object")
    for name, spec in routes.items():
        if not isinstance(name, str) or not name or not isinstance(spec, Mapping):
            raise PolicyInvalid("route_entry_malformed")
        if set(spec) - {"enabled", "trigger_tokens"}:
            raise PolicyInvalid("route_entry_unknown_field")
        entry: dict[str, Any] = {}
        if "enabled" in spec:
            entry["enabled"] = _flag(spec["enabled"], "route_enabled")
        if "trigger_tokens" in spec:
            entry["trigger_tokens"] = _trigger(spec["trigger_tokens"], "route")
        out["routes"][name] = entry
    return out


def effective_compaction(cfg: Mapping[str, Any] | None, route: str | None) -> dict[str, Any]:
    """Per-route effective settings: ``{proactive, trigger_tokens, despite}``."""
    cfg = cfg if isinstance(cfg, Mapping) else validate_compaction({})
    proactive = cfg["proactive"]
    spec = cfg["routes"].get(route or "", {})
    return {
        "proactive": spec.get("enabled", proactive["enabled"]),
        "trigger_tokens": spec.get("trigger_tokens", proactive["trigger_tokens"]),
        "despite": cfg["too_long_despite_other_failures"],
    }


def client_window(anthropic_beta: str | None) -> int:
    """The window the client asked for: 1M with a ``context-1m`` beta, else 200K."""
    return WINDOW_1M if CONTEXT_1M_BETA in (anthropic_beta or "") else WINDOW_DEFAULT


def over_client_window(tokens: int | None, limit: int | None, window: int) -> bool:
    """Whether upstream-reported numbers prove the request exceeds the client's own window."""
    if not window:
        return False
    if isinstance(tokens, int) and tokens > window:
        return True
    return isinstance(limit, int) and limit >= window


def too_long_message(tokens: int | None, limit: int | None) -> str:
    """The exact Anthropic phrasing Claude Code parses (``N tokens > M maximum``)."""
    if tokens and limit:
        return f"prompt is too long: {tokens} tokens > {limit} maximum"
    return "prompt is too long"


def context_species(upstream: str) -> str:
    """Strip the effort suffix: windows follow the model, not the thinking effort."""
    return _SUFFIX.sub("", str(upstream or "").strip())


def validate_overrides(doc: Any) -> dict[str, Any]:
    """Validate ``model-context-overrides.json`` (bare ``source/model`` keys with positive budgets)."""
    if not isinstance(doc, Mapping):
        raise PolicyInvalid("overrides_not_an_object")
    if set(doc) - {"overrides", "_comment"}:
        raise PolicyInvalid("overrides_unknown_section")
    table = doc.get("overrides")
    if not isinstance(table, Mapping):
        raise PolicyInvalid("overrides_missing_table")
    for upstream, spec in table.items():
        if not isinstance(upstream, str) or not _OVERRIDE_KEY.match(upstream):
            raise PolicyInvalid("override_key_is_not_a_bare_upstream")
        if not isinstance(spec, Mapping):
            raise PolicyInvalid("override_entry_not_an_object")
        if set(spec) - _OVERRIDE_FIELDS:
            raise PolicyInvalid("override_entry_unknown_field")
        value = spec.get("input_budget")
        if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= MAX_BUDGET:
            raise PolicyInvalid("override_budget_not_a_positive_int")
        for field_name in ("note", "source", "at"):
            if field_name in spec and not isinstance(spec[field_name], str):
                raise PolicyInvalid(f"override_{field_name}_not_a_string")
        if len(spec.get("note") or "") > _NOTE_MAX:
            raise PolicyInvalid("override_note_too_long")
    return dict(doc)


def validate_context_record(record: Any) -> dict[str, Any]:
    """Validate the reference record ``model-context.json`` (extracted/vendor/measured/disputed)."""
    if not isinstance(record, Mapping):
        raise PolicyInvalid("record_not_an_object")
    if "usable" in record:
        raise PolicyInvalid("usable_moved_to_overrides_file")
    for name in ("extracted", "vendor", "measured"):
        if not isinstance(record.get(name), Mapping):
            raise PolicyInvalid(f"record_missing_{name}")
    for spec in record["vendor"].values():
        if not isinstance(spec, Mapping) or not str(spec.get("source") or "").startswith("http"):
            raise PolicyInvalid("vendor_entry_needs_a_document_url")
    disputed = record.get("disputed")
    if disputed is not None:
        if not isinstance(disputed, Mapping):
            raise PolicyInvalid("disputed_not_an_object")
        for key, spec in disputed.items():
            if str(key).startswith("_"):
                continue
            if not isinstance(spec, Mapping) or not isinstance(spec.get("cpa_declares"), int):
                raise PolicyInvalid("disputed_entry_needs_the_declared_value")
            if not any(isinstance(spec.get(k), str) and spec[k].strip() for k in ("contradiction", "effect")):
                raise PolicyInvalid("disputed_entry_needs_a_reason")
    return dict(record)


def context_references(record: Mapping[str, Any] | None, upstream: str) -> dict[str, Any] | None:
    """Reference values shown to operators for one upstream (never used for routing)."""
    if record is None:
        return None
    key = context_species(upstream)
    prefix, _, name = key.partition("/")
    declared = (record.get("extracted") or {}).get("declared") or {}
    cpa = []
    for channel, models in sorted(declared.items()):
        if (channel == prefix or channel.startswith(prefix + "-")) and isinstance(models, Mapping):
            spec = models.get(name)
            if isinstance(spec, Mapping):
                cpa.append({"channel": channel, "context_length": spec.get("context_length"),
                            "max_completion_tokens": spec.get("max_completion_tokens")})
    known = [c["context_length"] for c in cpa if isinstance(c["context_length"], int)]
    disputed = (record.get("disputed") or {}).get(key)
    return {
        "cpa": cpa, "cpa_min": min(known) if known else None,
        "cpa_version": (record.get("extracted") or {}).get("cpa_version"),
        "vendor": (record.get("vendor") or {}).get(key), "measured": (record.get("measured") or {}).get(key),
        "disputed": disputed if isinstance(disputed, Mapping) else None,
    }


class _CompactionDoc(RootModel[dict[str, Any]]):
    @field_validator("root", mode="before")
    @classmethod
    def _validate(cls, value: Any) -> dict[str, Any]:
        try:
            return validate_compaction(value)
        except PolicyInvalid as exc:
            raise ValueError(str(exc)) from None


class _OverridesDoc(RootModel[dict[str, Any]]):
    @field_validator("root", mode="before")
    @classmethod
    def _validate(cls, value: Any) -> dict[str, Any]:
        try:
            return validate_overrides(value)
        except PolicyInvalid as exc:
            raise ValueError(str(exc)) from None


class _RecordDoc(RootModel[dict[str, Any]]):
    @field_validator("root", mode="before")
    @classmethod
    def _validate(cls, value: Any) -> dict[str, Any]:
        try:
            return validate_context_record(value)
        except PolicyInvalid as exc:
            raise ValueError(str(exc)) from None


class _HotLoaderAdapter:
    """Compatibility view exposing ``load()`` / ``refresh()`` / ``cached()`` over a ``ProjectedSnapshotLoader``."""

    def __init__(self, loader: ProjectedSnapshotLoader[Any], path: Path) -> None:
        self._loader, self._path = loader, path

    def cached(self) -> ResourceRevision | None:
        """Return the last published ``ResourceRevision`` without disk I/O."""
        return self._loader.cached().revision

    def refresh(self) -> ResourceRevision:
        """Reload from disk and return the ``ResourceRevision``, raising ``ManifestError`` if unavailable."""
        snap = self._loader.refresh()
        if snap.revision is None:
            raise ManifestError(f"Resource {self._path} unavailable: {snap.error or snap.status}")
        return snap.revision

    load = refresh


class HotDocument:
    """Hot-reloaded optional JSON document with atomic projected snapshot publication and a status view."""

    def __init__(self, path: Path | str | None, schema: type[BaseModel], *, label: str) -> None:
        self.label, self.path = label, (Path(path) if path is not None else None)
        self._lock = threading.Lock()
        self._background_active = self._has_refreshed = False
        self._projected: ProjectedSnapshotLoader[tuple[Any, float | None]] | None = (
            ProjectedSnapshotLoader(
                ResourceSpec(path=self.path, codec="json", schema=schema, reload_policy="last_good", optional=True),
                self._project, default_factory=lambda: (None, None),
            ) if self.path is not None else None
        )
        self._loader_adapter = _HotLoaderAdapter(self._projected, self.path) if self._projected and self.path else None

    @staticmethod
    def _project(revision: ResourceRevision) -> tuple[Any, float | None]:
        if revision.status == "missing_optional":
            return None, None
        val = revision.value
        return (val.root if isinstance(val, RootModel) else val), time.time()

    @property
    def loader(self) -> _HotLoaderAdapter | None:
        """Compatibility snapshot loader view (``None`` when no path is configured)."""
        return self._loader_adapter

    def set_background_mode(self, enabled: bool) -> None:
        """When enabled, ``get()`` serves the published in-memory snapshot without disk I/O."""
        with self._lock:
            self._background_active = bool(enabled)

    def refresh(self) -> dict[str, Any] | None:
        """Reload from disk (intended for off-loop threads) and atomically publish value and status."""
        if self._projected is None:
            return None
        snapshot = self._projected.refresh()
        with self._lock:
            self._has_refreshed = True
        return snapshot.view[0] if snapshot.view is not None else None

    def get(self) -> dict[str, Any] | None:
        """The current (or last-good) validated document, or ``None`` when absent or never valid."""
        if self._projected is None:
            return None
        with self._lock:
            bg = self._background_active
        if bg:
            snapshot = self._projected.load(cached_only=True)
            return snapshot.view[0] if snapshot.view is not None else None
        return self.refresh()

    def status(self) -> dict[str, Any]:
        """Load status of the most recent published epoch."""
        path_str = str(self.path) if self.path is not None else None
        base: dict[str, Any] = {
            "configured": self._projected is not None, "status": "disabled", "path": path_str,
            "sha256": None, "loaded_at": None, "error": None, "serving_last_good": False,
        }
        if self._projected is None:
            return base
        snapshot: ProjectedSnapshot[tuple[Any, float | None]] = self._projected.cached()
        with self._lock:
            refreshed = self._has_refreshed
        if not refreshed and snapshot.status == "unavailable" and snapshot.revision is None:
            return base
        return {
            **base, "status": snapshot.status,
            "sha256": snapshot.revision.digest if snapshot.revision and snapshot.revision.digest else None,
            "loaded_at": snapshot.view[1] if snapshot.view is not None else None,
            "error": snapshot.error, "serving_last_good": snapshot.status == "last_good_degraded",
        }


def compaction_document(path: Path | str | None) -> HotDocument:
    """Hot-reloaded ``compaction.json``."""
    return HotDocument(path, _CompactionDoc, label="compaction.json")


def overrides_document(path: Path | str | None) -> HotDocument:
    """Hot-reloaded ``model-context-overrides.json``."""
    return HotDocument(path, _OverridesDoc, label="model-context-overrides.json")


def record_document(path: Path | str | None) -> HotDocument:
    """Hot-reloaded reference record ``model-context.json``."""
    return HotDocument(path, _RecordDoc, label="model-context.json")


def context_budget(overrides: Mapping[str, Any] | None, upstream: str) -> int | None:
    """The operator-written input budget for an upstream, or ``None`` (pass-through)."""
    spec = ((overrides or {}).get("overrides") or {}).get(context_species(upstream))
    if isinstance(spec, Mapping) and isinstance(spec.get("input_budget"), int):
        return spec["input_budget"]
    return None


def tokenizer_family(upstream: str) -> str | None:
    """Tokenizer family used to propagate an upstream-reported limit to siblings only."""
    model = str(upstream or "").lower().split("/", 1)[-1].split("(", 1)[0]
    if "gemini" in model:
        return "gemini"
    if "claude" in model:
        return "claude"
    if model.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    return None


class CompactionLedger:
    """Per-session highest observed main-loop input tokens with re-ask growth rules."""

    def __init__(self, path: Path | str | None = None, *, cap: int = 512, ttl: float = 24 * 3600,
                 clock: Callable[[], float] = time.time) -> None:
        self.cap = cap
        self.ttl = ttl
        self.clock = clock
        self._lock = threading.Lock()
        self.entries: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
        self.counts: collections.Counter[str] = collections.Counter()
        self.recent: collections.deque[dict[str, Any]] = collections.deque(maxlen=8)
        self._writer = CoalescingJsonWriter(path, self._payload, name="compaction-ledger")
        doc, self.error = read_json_document(self._writer.path)
        if isinstance(doc, Mapping):
            self._restore(doc)

    @property
    def writer(self) -> CoalescingJsonWriter:
        return self._writer

    def _restore(self, doc: Mapping[str, Any]) -> None:
        items = doc.get("entries")
        if not isinstance(items, Mapping):
            self.error = "ledger_malformed"
            return
        now = self.clock()
        loaded = []
        for key, item in items.items():
            if not isinstance(key, str) or not key or not isinstance(item, Mapping):
                continue
            tokens, at = item.get("tokens"), item.get("at")
            if (not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0
                    or not isinstance(at, (int, float)) or isinstance(at, bool) or now - at > self.ttl):
                continue
            req_bytes = item.get("bytes", 0)
            req_bytes = req_bytes if isinstance(req_bytes, int) and not isinstance(req_bytes, bool) and req_bytes > 0 else 0
            candidate = item.get("candidate") if isinstance(item.get("candidate"), str) and item.get("candidate") else None
            asked = bool(item.get("asked"))
            asked_tokens = item.get("asked_tokens", 0)
            asked_tokens = (
                asked_tokens
                if asked and isinstance(asked_tokens, int) and not isinstance(asked_tokens, bool) and asked_tokens > 0
                else (tokens if asked else 0)
            )
            asked_bytes = item.get("asked_bytes", 0)
            asked_bytes = (
                asked_bytes
                if asked and isinstance(asked_bytes, int) and not isinstance(asked_bytes, bool) and asked_bytes > 0
                else (req_bytes if asked else 0)
            )
            loaded.append((float(at), key, {"tokens": tokens, "bytes": req_bytes, "candidate": candidate,
                                            "at": float(at), "asked": asked, "asked_tokens": asked_tokens,
                                            "asked_bytes": asked_bytes}))
        loaded.sort(key=lambda item: item[0])
        for _, key, entry in loaded[-self.cap:]:
            self.entries[key] = entry
        counts = doc.get("counts")
        if isinstance(counts, Mapping):
            for name in _PERSISTED_COUNTS:
                value = counts.get(name)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    self.counts[name] = value
        recent = doc.get("recent")
        if isinstance(recent, list):
            for event in recent[-8:]:
                if not isinstance(event, Mapping):
                    continue
                ev_at = event.get("at")
                ev_tokens = event.get("tokens")
                if (event.get("kind") in _RECENT_KINDS
                        and isinstance(ev_at, (int, float)) and not isinstance(ev_at, bool) and ev_at > 0
                        and isinstance(ev_tokens, int) and not isinstance(ev_tokens, bool) and ev_tokens > 0):
                    self.recent.append({"at": float(ev_at), "kind": event["kind"], "tokens": ev_tokens})

    def _payload(self) -> dict[str, Any]:
        with self._lock:
            now = self.clock()
            return {
                "version": LEDGER_VERSION,
                "entries": {k: dict(v) for k, v in self.entries.items() if now - v["at"] <= self.ttl},
                "counts": {k: int(v) for k, v in self.counts.items() if k in _PERSISTED_COUNTS and v > 0},
                "recent": list(self.recent),
            }

    @staticmethod
    def _should_rearm(entry: Mapping[str, Any], tokens: int, request_bytes: int) -> bool:
        if not entry.get("asked"):
            return False
        asked_tokens = entry.get("asked_tokens") or 0
        if asked_tokens > 0 and tokens >= asked_tokens + REASK_GROWTH_TOKENS:
            return True
        asked_bytes = entry.get("asked_bytes") or 0
        return bool(asked_bytes > 0 and request_bytes and request_bytes >= asked_bytes * REASK_GROWTH_RATIO)

    def _get_locked(self, key: str) -> dict[str, Any] | None:
        entry = self.entries.get(key)
        if entry is None:
            return None
        if self.clock() - entry["at"] > self.ttl:
            del self.entries[key]
            return None
        return entry

    def _store_locked(self, key: str, entry: dict[str, Any]) -> None:
        self.entries[key] = entry
        self.entries.move_to_end(key)
        while len(self.entries) > self.cap:
            self.entries.popitem(last=False)

    def _carry_asked(self, prev: dict[str, Any] | None, tokens: int, req_bytes: int) -> tuple[bool, int, int]:
        if prev is None:
            return False, 0, 0
        if self._should_rearm(prev, tokens, req_bytes):
            self.counts["rearmed"] += 1
            return False, 0, 0
        asked = bool(prev.get("asked"))
        return asked, (prev.get("asked_tokens", 0) if asked else 0), (prev.get("asked_bytes", 0) if asked else 0)

    def record(self, key: str | None, tokens: int, request_bytes: int, candidate: str) -> None:
        """A main-loop request succeeded with ``tokens`` total input (keeps the highest unless shrunk)."""
        if not key or not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
            return
        req_bytes = int(request_bytes or 0)
        with self._lock:
            prev = self._get_locked(key)
            if prev and prev["bytes"] and req_bytes and req_bytes < prev["bytes"] * SHRUNK_RATIO:
                prev = None
            eff_tokens = max(prev["tokens"], tokens) if prev else tokens
            eff_bytes = max(prev["bytes"], req_bytes) if prev else req_bytes
            asked, asked_tokens, asked_bytes = self._carry_asked(prev, eff_tokens, eff_bytes)
            self._store_locked(key, {"tokens": eff_tokens, "bytes": eff_bytes, "candidate": candidate,
                                     "at": self.clock(), "asked": asked, "asked_tokens": asked_tokens,
                                     "asked_bytes": asked_bytes})
            self.counts["recorded"] += 1
        self._writer.changed()

    def observe(self, key: str | None, tokens: int, request_bytes: int = 0) -> None:
        """Raise the session's observed input from another measurement (never lowers, never moves the carrier)."""
        if not key or not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
            return
        req_bytes = int(request_bytes or 0)
        with self._lock:
            prev = self._get_locked(key)
            if prev is not None and tokens <= prev["tokens"]:
                return
            eff_bytes = max(prev["bytes"], req_bytes) if prev else req_bytes
            asked, asked_tokens, asked_bytes = self._carry_asked(prev, tokens, eff_bytes)
            self._store_locked(key, {"tokens": tokens, "bytes": eff_bytes,
                                     "candidate": prev["candidate"] if prev else None, "at": self.clock(),
                                     "asked": asked, "asked_tokens": asked_tokens, "asked_bytes": asked_bytes})
            self.counts["observed"] += 1
        self._writer.changed()

    def peek(self, key: str | None) -> dict[str, int] | None:
        """Read-only ``{tokens, bytes}`` of a live session entry without altering ``asked`` state."""
        if not key:
            return None
        with self._lock:
            entry = self._get_locked(key)
            if not entry or entry.get("tokens", 0) <= 0 or entry.get("bytes", 0) <= 0:
                return None
            return {"tokens": entry["tokens"], "bytes": entry["bytes"]}

    def carrier(self, key: str | None) -> str | None:
        """Candidate that answered the session's last main-loop request."""
        if not key:
            return None
        with self._lock:
            entry = self._get_locked(key)
            return entry["candidate"] if entry else None

    def forget(self, key: str | None) -> None:
        """Clear a session after its compaction request succeeded."""
        if not key:
            return
        with self._lock:
            popped = self.entries.pop(key, None)
            if popped is None:
                return
            self.counts["compaction_seen"] += 1
            self.recent.append({"at": float(self.clock()), "kind": "compaction_seen", "tokens": popped["tokens"]})
        self._writer.changed()

    def decide(self, key: str | None, request_bytes: int, trigger: int) -> int | None:
        """Return the recorded tokens when this main request should first compact, else ``None``."""
        if not key:
            return None
        with self._lock:
            entry = self._get_locked(key)
            if entry is None or entry["tokens"] < trigger:
                return None
            if entry["bytes"] and request_bytes and request_bytes < entry["bytes"] * SHRUNK_RATIO:
                del self.entries[key]
                self.counts["shrunk"] += 1
                changed, result = True, None
            else:
                if self._should_rearm(entry, entry["tokens"], int(request_bytes or 0)):
                    entry.update(asked=False, asked_tokens=0, asked_bytes=0)
                    self.counts["rearmed"] += 1
                if entry["asked"]:
                    self.counts["already_asked"] += 1
                    return None
                entry.update(asked=True, asked_tokens=entry["tokens"],
                             asked_bytes=int(request_bytes or entry["bytes"] or 0))
                self.counts["asked"] += 1
                self.recent.append({"at": float(self.clock()), "kind": "asked", "tokens": entry["tokens"]})
                changed, result = True, entry["tokens"]
        if changed:
            self._writer.changed()
        return result

    def stats(self) -> dict[str, Any]:
        """Session count, largest tokens, waiting sessions and counters (numbers only)."""
        with self._lock:
            now = self.clock()
            live = [e for e in self.entries.values() if now - e["at"] <= self.ttl]
            out: dict[str, Any] = {
                "sessions": len(live), "largest_tokens": max((e["tokens"] for e in live), default=0),
                "waiting_for_compaction": sum(1 for e in live if e["asked"]), "counts": dict(self.counts),
                "recent": list(self.recent),
            }
        if self._writer.path is not None:
            out["persisted"] = True
            if self.error:
                out["error"] = self.error
        return out


CountTokens = Callable[[str, dict[str, Any]], Awaitable[int | None]]


class ContextProbe:
    """Per-request context verdicts: byte upper bound first, one token count per species, cached per candidate.

    Verdicts: ``pass_through`` (no override), ``fits``, ``too_long`` (skip without cooldown),
    ``unknown`` (send and let the upstream decide).
    """

    def __init__(self, body: Mapping[str, Any], raw_len: int, *, countable: bool,
                 budget_for: Callable[[str], int | None], count: CountTokens | None) -> None:
        self.body = body
        self.raw_len = raw_len
        self.countable = countable and count is not None
        self.has_media = has_media(body.get("messages"))
        self._budget_for = budget_for
        self._count = count
        self.counts: dict[str, int | None] = {}
        self.verdicts: dict[str, tuple[str, dict[str, Any]]] = {}
        self.stats: dict[str, dict[str, int]] = {}

    def _note(self, species: str, verdict: str) -> None:
        bucket = self.stats.setdefault(species, {})
        bucket[verdict] = bucket.get(verdict, 0) + 1

    async def _tokens(self, species: str) -> int | None:
        if species not in self.counts:
            assert self._count is not None
            payload: dict[str, Any] = {"model": species, "messages": list(self.body.get("messages") or [])}
            for key in ("system", "tools"):
                if self.body.get(key):
                    payload[key] = self.body[key]
            try:
                self.counts[species] = await self._count(species, payload)
            except Exception:
                self.counts[species] = None
        return self.counts[species]

    async def verdict(self, candidate: str, upstream: str) -> tuple[str, dict[str, Any]]:
        """Return the cached or newly computed verdict for one candidate."""
        if candidate in self.verdicts:
            return self.verdicts[candidate]
        budget = self._budget_for(upstream)
        detail: dict[str, Any] = {"budget": budget, "bytes": self.raw_len}
        species = context_species(upstream)
        if budget is None:
            out = ("pass_through", detail)
        elif not self.has_media and self.raw_len <= budget:
            out = ("fits", detail)
        elif not self.countable:
            out = ("unknown", {**detail, "why": "not_countable"})
        else:
            tokens = await self._tokens(species)
            detail["tokens"] = tokens
            if tokens is None:
                out = ("unknown", {**detail, "why": "count_failed"})
            elif tokens > budget:
                out = ("too_long", detail)
            elif self.has_media:
                out = ("unknown", {**detail, "why": "media_not_counted"})
            else:
                out = ("fits", detail)
        if out[0] != "pass_through":
            self._note(species, out[0])
        self.verdicts[candidate] = out
        return out

