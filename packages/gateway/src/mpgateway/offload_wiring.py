"""Bind the offload classifier pipeline to the gateway's ``/v1/messages`` ingress.

Production properties:
- Never take the proxy down: any wrapper failure returns ``None`` so the caller runs its normal
  route loop directly.
- One bad request may not switch offload off permanently: client disconnects (``ClientDisconnect``)
  are not wrapper faults, and only ``fail_streak`` consecutive faults trigger a bounded
  ``cool_off_s`` pause after which offload re-engages automatically.
- Observation is supported via ``apply=False``: decisions are journalled content-free while the
  original request runs unchanged.
- Compaction preflight runs before classification or trimming so the compaction ledger checks the
  client's full main-loop request, and exact token measurements taken during preparation are fed
  back to ``CompactionLedger.observe`` without altering the carrier.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fastapi
from starlette.requests import ClientDisconnect

from mpgateway_offload import claude_code_requests as CC
from mpgateway_offload import offload_decision_gate as DG
from mpgateway_offload import offload_router as R
from mpgateway_offload import offload_runtime as RT
from mpgateway_offload import prep_pool as pool_mod
from mpgateway_offload.offload_eval import encoded
from mpgateway_offload.offload_journal import Journal

from .context import CompactionLedger, effective_compaction, too_long_message
from .responses import fatal_outcome
from .shaping import REQUEST_CLASS_HEADER, header_value, session_key
from .streams import estimate_tokens

_LOGGER = logging.getLogger(__name__)
VERSION = "offload-wiring-v2"
_EXACT_TTL_S = 300.0
_EXACT_CAP = 1024
DEFAULT_FREE_CHANNELS: frozenset[str] = frozenset({"antigravity", "aistudio", "opencode"})
DEFAULT_PROBE_BUDGET_TOKENS: int | None = None
DEFAULT_MAX_STAGE2_PROBE_BYTES: int | None = None
DEFAULT_HOT_CACHE_MIN_TOKENS = 100_000

RunRoute = Callable[..., Awaitable[fastapi.Response]]
CountModelFn = Callable[[str, Mapping[str, Any]], int | None]


class _ExactCount(int):
    """Marker on ints returned by an exact upstream token counter (never set on estimates)."""

    exact = True


def _sanitize_for_anthropic_count(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize a copy for ``/v1/messages/count_tokens``: replace omitted media placeholders,
    ``tool_reference`` and dynamic tool updates with text so strict Anthropic validation succeeds."""
    tool_map: dict[str, dict[str, Any]] = {}
    for raw in payload.get("tools") or []:
        if isinstance(raw, Mapping) and isinstance(raw.get("name"), str) and raw["name"]:
            tool_map[raw["name"]] = {"name": raw["name"], "description": raw.get("description", ""),
                                     "parameters": raw.get("input_schema") or {}}

    def clean_blocks(content: Any) -> Any:
        if not isinstance(content, list):
            return content
        out: list[Any] = []
        for blk in content:
            if not isinstance(blk, Mapping):
                out.append(blk)
                continue
            kind = blk.get("type")
            if kind in ("image", "document"):
                src = blk.get("source") if isinstance(blk.get("source"), Mapping) else {}
                out.append({"type": "text", "text": "[omitted media]"} if src.get("type") == "omitted" else dict(blk))
            elif kind == "tool_reference":
                tname = blk.get("tool_name") or ""
                spec = tool_map.get(str(tname)) or {"name": tname}
                out.append({"type": "text", "text": json.dumps(spec, ensure_ascii=False)})
            elif kind in ("tool_addition", "tool_removal"):
                out.append({"type": "text", "text": json.dumps(dict(blk), ensure_ascii=False)})
            elif kind == "tool_result":
                copied = dict(blk)
                copied["content"] = clean_blocks(blk.get("content", ""))
                out.append(copied)
            else:
                out.append(dict(blk))
        return out

    body: dict[str, Any] = {"messages": []}
    for message in payload.get("messages") or []:
        if isinstance(message, Mapping):
            body["messages"].append({"role": message.get("role", "user"),
                                     "content": clean_blocks(message.get("content", ""))})
    if payload.get("system"):
        body["system"] = clean_blocks(payload["system"])
    if payload.get("tools"):
        body["tools"] = payload["tools"]
    return body


def _flatten_text_for_count(payload: Mapping[str, Any]) -> str:
    """Flatten readable text and tool definitions for Gemini ``countTokens`` and offline estimation."""
    parts: list[str] = []

    def walk(val: Any) -> None:
        if isinstance(val, str):
            if val:
                parts.append(val)
        elif isinstance(val, list):
            for item in val:
                walk(item)
        elif isinstance(val, Mapping):
            kind = val.get("type")
            if kind in ("image", "document"):
                return
            if kind == "tool_use":
                parts.append(json.dumps({"name": val.get("name"), "input": val.get("input")}, ensure_ascii=False))
                return
            for key, item in val.items():
                if key != "data":
                    walk(item)

    walk(payload.get("system"))
    walk(payload.get("tools"))
    walk(payload.get("messages"))
    return "\n".join(parts) or " "


@dataclass(frozen=True)
class RouteCandidateObservation:
    """One traversed candidate for an offload route with its species, channel, and health state."""

    species: str
    channel: str
    healthy: bool
    from_table: bool


def _species_name(upstream: Any) -> str:
    return str(upstream or "").split("(", 1)[0].strip()


def _declaration_from_table(table: Any) -> dict[str, Any] | None:
    if table is None:
        return None
    if isinstance(table, Mapping) and isinstance(table.get("routes"), Mapping):
        return dict(table)
    members = getattr(table, "members", None)
    explicit = getattr(table, "explicit", None)
    routes: dict[str, list[dict[str, Any]]] = {}
    if isinstance(members, Mapping):
        for name, items in members.items():
            routes[str(name)] = [dict(item) for item in items if isinstance(item, Mapping)]
    if isinstance(explicit, Mapping):
        for name, specs in explicit.items():
            routes.setdefault(str(name), [
                {"upstream": getattr(spec, "upstream", None) or getattr(spec, "model", "")}
                for spec in specs if getattr(spec, "enabled", True)])
    if not routes:
        return None
    return {"routes": routes, "premium_routes": list(getattr(table, "premium_routes", None) or [])}


def iter_route_candidates(
    route: str | None, *, route_table: Any, health: Any, declaration: Mapping[str, Any] | None,
    include_raw_fallback: bool = False,
) -> Iterator[RouteCandidateObservation]:
    """Yield route candidate observations from ``route_table`` and optional raw declaration fallback."""
    if not route:
        return
    table_used = False
    if route_table is not None and callable(getattr(route_table, "ordered", None)):
        table_obs: list[RouteCandidateObservation] = []
        try:
            is_cooling = (lambda cand: bool(health.skip_reason(cand))) if health is not None else (lambda _: False)
            for rname, cand in route_table.ordered(route, is_cooling):
                spec = route_table.candidate_spec(rname, cand)
                upstream = (spec.upstream or spec.model) if spec is not None else cand
                sp = _species_name(upstream)
                skip_ch = (spec.channel if spec is not None else "") or ""
                ch = (skip_ch or (sp.split("/", 1)[0] if "/" in sp else "")).strip().lower()
                sp_key = sp.replace("/", "-").strip("-") if sp else None
                skipped = bool(health is not None and health.skip_reason(
                    cand, channel=skip_ch, **({} if include_raw_fallback else {"species_key": sp_key})))
                if sp:
                    table_obs.append(RouteCandidateObservation(sp, ch, not skipped, True))
            table_used = True
        except Exception:  # noqa: BLE001
            table_used = False
        yield from table_obs
    if table_used and not include_raw_fallback:
        return
    for member in ((declaration or {}).get("routes") or {}).get(route) or []:
        if not isinstance(member, Mapping) or not (sp := _species_name(member.get("upstream"))):
            continue
        ch = sp.split("/", 1)[0].strip().lower() if "/" in sp else ""
        cand_key = sp.replace("/", "-").strip("-")
        skipped = bool(not include_raw_fallback and health is not None and cand_key
                       and health.skip_reason(cand_key, channel=ch))
        yield RouteCandidateObservation(sp, ch, not skipped, False)


def _healthy_candidates_for_route(route: str | None, *, route_table: Any, health: Any,
                                  declaration: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """Return currently healthy ``(species, channel)`` pairs for ``route`` in dispatch order."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for obs in iter_route_candidates(route, route_table=route_table, health=health, declaration=declaration):
        if obs.healthy and obs.species not in seen:
            seen.add(obs.species)
            out.append((obs.species, obs.channel))
    return out


def _active_models_for_route(route: str | None, *, route_table: Any, health: Any,
                             declaration: Mapping[str, Any] | None,
                             explicit_model: str | None = None) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    buckets: dict[int, list[str]] = {0: [_species_name(explicit_model)] if explicit_model else [], 1: [], 2: [], 3: []}
    for obs in iter_route_candidates(
        route, route_table=route_table, health=health, declaration=declaration, include_raw_fallback=True,
    ):
        buckets[1 if obs.from_table and obs.healthy else 2 if obs.from_table else 3].append(obs.species)
    for bucket in buckets.values():
        for name in bucket:
            if name and "/" in name and name not in seen:
                seen.add(name)
                out.append(name)
    return out


class _ExactCountCache:
    """Thread-safe bounded TTL cache for exact upstream token counts."""

    def __init__(self, cap: int = _EXACT_CAP, ttl_s: float = _EXACT_TTL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._cap = cap
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[tuple[str, str, str], tuple[int, float]] = collections.OrderedDict()

    def get(self, key: tuple[str, str, str]) -> int | None:
        now = self._clock()
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                return None
            if now - hit[1] > self._ttl_s:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return hit[0]

    def put(self, key: tuple[str, str, str], value: int) -> None:
        with self._lock:
            self._entries[key] = (value, self._clock())
            self._entries.move_to_end(key)
            while len(self._entries) > self._cap:
                self._entries.popitem(last=False)


class OffloadWiring:
    """Gateway-side lifecycle, circuit breaker, compaction preflight and request driver for offload."""

    def __init__(
        self,
        *,
        policy: Callable[[], Mapping[str, Any] | None],
        claude_features: Callable[[], Mapping[str, Any] | None],
        data_dir: Path | None,
        classifier_route: str | None,
        offload_route: str,
        ledger: CompactionLedger | None,
        compaction: Callable[[], Mapping[str, Any]],
        apply: bool = False,
        prep_workers: int = 4,
        prep_queue: int = 8,
        hold_budget_s: float = 30.0,
        fast_path_route: str | None = None,
        accept_client_features: bool = False,
        accept_auxiliary_features: bool = True,
        carries_tool_result_images: bool = True,
        declaration: Callable[[], Any] | None = None,
        budget_for: Callable[[str], int | None] | None = None,
        health: Any = None,
        thinking: Any = None,
        count_model: CountModelFn | None = None,
        decision_client: Any = None,
        decision_gate: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
        record_decision_usage: Callable[..., None] | None = None,
        log_sink: Any = None,
        fail_streak: int = 3,
        cool_off_s: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
        human_guard: bool = True,
        shadow: Callable[[dict[str, Any], bytes], None] | None = None,
        pricing: Any = None,
        last_primary_served: Callable[[str], tuple[float, str, str] | None] | None = None,
        free_channels: Any = None,
        probe_budget_tokens: int | None = DEFAULT_PROBE_BUDGET_TOKENS,
        max_stage2_probe_bytes: int | None = DEFAULT_MAX_STAGE2_PROBE_BYTES,
        require_stage1_for_stage2: bool = True,
        hot_cache_min_tokens: int = DEFAULT_HOT_CACHE_MIN_TOKENS,
        stage2_breaker: RT.Stage2Breaker | None = None,
    ) -> None:
        self._policy = policy
        self._claude_features = claude_features
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._classifier_route = (classifier_route or "").strip() or None
        self._offload_route = (offload_route or "offload").strip()
        self._fast_path_route = (fast_path_route or os.environ.get("OFFLOAD_FAST_PATH_ROUTE", "")).strip() or None
        self._ledger = ledger
        self._compaction = compaction
        self._apply = bool(apply)
        self._prep_workers = int(prep_workers)
        self._prep_queue = int(prep_queue)
        self._hold_budget_s = float(hold_budget_s)
        self._accept_client_features = bool(accept_client_features)
        self._accept_auxiliary_features = bool(accept_auxiliary_features)
        self._carries_tool_result_images = bool(carries_tool_result_images)
        self._declaration = declaration
        self._budget_for = budget_for
        self._health = health
        self._thinking = thinking
        self._count_model = count_model
        self._decision_client = decision_client
        self._explicit_gate = decision_gate
        self._record_decision_usage = record_decision_usage
        self._log_sink = log_sink
        self._fail_streak = max(1, int(fail_streak))
        self._cool_off_s = float(cool_off_s)
        self._clock = clock
        self._human_guard = bool(human_guard)
        self._shadow = shadow
        self._pricing = pricing
        self._last_primary_served = last_primary_served
        if free_channels is None:
            raw_free = os.environ.get("OFFLOAD_FREE_CHANNELS", "").strip()
            self._free_channels = (
                frozenset(c.strip().lower() for c in raw_free.split(",") if c.strip())
                if raw_free else DEFAULT_FREE_CHANNELS
            )
        else:
            self._free_channels = frozenset(str(c).strip().lower() for c in free_channels if str(c).strip())
        self._probe_budget_tokens = (
            int(probe_budget_tokens)
            if isinstance(probe_budget_tokens, int) and not isinstance(probe_budget_tokens, bool) and probe_budget_tokens > 0
            else None
        )
        self._max_stage2_probe_bytes = (
            int(max_stage2_probe_bytes)
            if isinstance(max_stage2_probe_bytes, int) and not isinstance(max_stage2_probe_bytes, bool) and max_stage2_probe_bytes > 0
            else None
        )
        self._require_stage1_for_stage2 = bool(require_stage1_for_stage2)
        self._hot_cache_min_tokens = max(0, int(hot_cache_min_tokens))
        self._stage2_breaker = stage2_breaker if stage2_breaker is not None else RT.Stage2Breaker(clock=clock)

        self._disabled = not bool(self._classifier_route)
        self._failures = 0
        self._off_until = 0.0
        self._last_error: str | None = None
        self._count_paths: collections.Counter[str] = collections.Counter()
        self._exact_cache = _ExactCountCache(clock=clock)
        self._pool: pool_mod.PreparationPool | None = None
        self._journal = Journal(
            self._data_dir / "offload-decisions.jsonl" if self._data_dir is not None else None)
        self._gate: Callable[..., Awaitable[dict[str, Any] | None]] | None = None
        self._handler: Callable[..., Awaitable[Any]] | None = None
        self._built_key: tuple[Any, ...] | None = None
        self._shadow_tasks: set[asyncio.Task[Any]] = set()

    def _ensure_pool(self) -> pool_mod.PreparationPool:
        if self._pool is None:
            self._pool = pool_mod.PreparationPool(workers=self._prep_workers, queued=self._prep_queue)
        return self._pool

    def _gate_callable(self) -> Callable[..., Awaitable[dict[str, Any] | None]] | None:
        if self._explicit_gate is not None:
            raw_gate = self._explicit_gate
        elif self._decision_client is not None:
            if self._gate is None:
                self._gate = DG.make_decision_gate(
                    self._decision_client, policy_getter=self._policy,
                    record_usage=self._record_decision_usage, clock=self._clock)
            raw_gate = self._gate
        else:
            return None

        async def gated(probe_body: Mapping[str, Any], *, remaining: float = 5.0) -> dict[str, Any] | None:
            pol = self._policy()
            if isinstance(pol, Mapping):
                if not pol.get("enabled", True):
                    return None
                if not (pol.get("offload_gate") or {}).get("enabled", True):
                    return None
            return await raw_gate(probe_body, remaining=remaining)

        return gated

    def _features_record(self) -> dict[str, Any] | None:
        raw = self._claude_features()
        if raw is None:
            return None
        if isinstance(raw, Mapping) and raw.get("mechanism") == CC.VERSION:
            return dict(raw)
        try:
            return CC.recorded(dict(raw), check_install=False)
        except Exception as exc:  # noqa: BLE001 - missing/bad features degrade to classify-only
            _LOGGER.warning("offload features unavailable (%s); classifying only", type(exc).__name__)
            return None

    def _resolve_declaration(self) -> tuple[dict[str, Any], Any]:
        source = self._declaration() if callable(self._declaration) else None
        decl = _declaration_from_table(source)
        if decl is None:
            routes: dict[str, list[dict[str, Any]]] = {self._offload_route: []}
            if self._classifier_route:
                routes[self._classifier_route] = []
            if self._fast_path_route:
                routes[self._fast_path_route] = []
            decl = {"routes": routes, "premium_routes": []}
        return decl, source

    def _fast_route_for(self, decl: Mapping[str, Any]) -> str | None:
        if self._fast_path_route:
            return self._fast_path_route
        routes = decl.get("routes") or {}
        return next((name for name in ("auxiliary-fast", "general-fast") if name in routes), None)

    def _budget_fn(self, route: str | None) -> Callable[[], int | None]:
        def current() -> int | None:
            if not route or self._budget_for is None:
                return None
            decl, table = self._resolve_declaration()
            models = _active_models_for_route(route, route_table=table, health=self._health, declaration=decl)
            if not models:
                return None
            try:
                return self._budget_for(models[0])
            except Exception:  # noqa: BLE001
                return None

        return current

    def _token_measure(self, route_or_model: str | None) -> Callable[[Mapping[str, Any]], int]:
        explicit_model = route_or_model if (isinstance(route_or_model, str) and "/" in route_or_model) else None
        route = None if explicit_model is not None else route_or_model

        def measure(payload: Mapping[str, Any]) -> int:
            if callable(self._count_model):
                decl, table = self._resolve_declaration()
                models = _active_models_for_route(
                    route, route_table=table, health=self._health, declaration=decl, explicit_model=explicit_model)
                sanitized_anthropic: dict[str, Any] | None = None
                gemini_text: str | None = None
                other_payload: Mapping[str, Any] | None = None

                def unframed(body: Mapping[str, Any]) -> Mapping[str, Any]:
                    return self._thinking.without_unframed(body)[0] if self._thinking is not None else body

                countable = [m for m in models if not m.split("/", 1)[0].strip().lower() == "antigravity"]
                for cand_model in countable[:3]:
                    prefix = cand_model.split("/", 1)[0]
                    try:
                        if prefix in ("gemini", "vertex-api", "aistudio") and (
                            prefix == "gemini" or "gemini" in cand_model.split("/", 1)[1].lower()
                        ):
                            if gemini_text is None:
                                other_payload = other_payload if other_payload is not None else unframed(payload)
                                gemini_text = _flatten_text_for_count(other_payload)
                            count_body: dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": gemini_text}]}]}
                            kind = "cpa_gemini"
                        elif prefix in ("claude", "claude-api"):
                            if sanitized_anthropic is None:
                                sanitized_anthropic = _sanitize_for_anthropic_count(payload)
                                if self._thinking is not None:
                                    sanitized_anthropic, _ = self._thinking.for_native_claude(sanitized_anthropic)
                            count_body = {"model": cand_model, **sanitized_anthropic}
                            kind = "cpa_anthropic"
                        else:
                            other_payload = other_payload if other_payload is not None else unframed(payload)
                            count_body = {"model": cand_model, "messages": other_payload.get("messages") or []}
                            for k in ("system", "tools"):
                                if other_payload.get(k):
                                    count_body[k] = other_payload[k]
                            kind = "cpa_openai"
                        raw = encoded(count_body)
                        key = (cand_model, kind, hashlib.sha256(raw).hexdigest())
                        cached = self._exact_cache.get(key)
                        if cached is not None:
                            self._count_paths["memo"] += 1
                            return _ExactCount(cached)
                        pool_mod.remaining()
                        value = self._count_model(cand_model, count_body)
                        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                            self._exact_cache.put(key, value)
                            self._count_paths[kind] += 1
                            return _ExactCount(value)
                    except pool_mod.WorkExpired:
                        raise
                    except Exception:  # noqa: BLE001
                        continue
            pool_mod.remaining()
            counted = estimate_tokens(payload)
            if isinstance(counted, int) and counted > 0:
                self._count_paths["tiktoken"] += 1
                return counted
            self._count_paths["byte_fallback"] += 1
            return max(1, int(math.ceil(len(encoded(payload)) / 2.2)))

        return measure

    def _observe_main_tokens(self, headers: Mapping[str, str], body: dict[str, Any],
                             tokens: int, request_bytes: int) -> None:
        if self._ledger is None:
            return
        if (header_value(headers, REQUEST_CLASS_HEADER) or "").strip().lower() != "main":
            return
        key = session_key(headers, body)
        if key:
            self._ledger.observe(key, tokens, request_bytes)

    def compaction_preflight(self, payload: Mapping[str, Any], headers: Mapping[str, str],
                             body_bytes: int) -> fastapi.Response | None:
        """Public wrapper for proactive compaction preflight (used on pure-claude server-review bypasses)."""
        return self._compaction_preflight(payload, headers, body_bytes)

    def _compaction_preflight(self, payload: Mapping[str, Any], headers: Mapping[str, str],
                              body_bytes: int) -> fastapi.Response | None:
        if self._ledger is None:
            return None
        if (header_value(headers, REQUEST_CLASS_HEADER) or "").strip().lower() != "main":
            return None
        key = session_key(headers, payload)
        if not key:
            return None
        model = str(payload.get("model") or "")
        cfg = effective_compaction(self._compaction(), model)
        if not cfg.get("proactive"):
            return None
        tokens = self._ledger.decide(key, body_bytes, cfg["trigger_tokens"])
        if tokens is None:
            return None
        message = too_long_message(tokens, cfg["trigger_tokens"])
        outcome = fatal_outcome(
            message, 400,
            stream=bool(payload.get("stream")), path="/v1/messages", kind="too_long",
            too_long_tokens=tokens, too_long_limit=cfg["trigger_tokens"])
        submit = getattr(self._log_sink, "submit", None) if self._log_sink is not None else None
        if callable(submit):
            try:
                submit({
                    "provider": "cpa",
                    "model": model,
                    "upstream_model": "proactive-compaction",
                    "_log_upstream": "proactive-compaction",
                    "status": "error",
                    "stream": bool(payload.get("stream")),
                    "error_details": message,
                    "_log_path": "/v1/messages",
                    "_log_request": dict(payload),
                    "_log_response": outcome.body,
                    "metadata": {
                        "virtual_route": model,
                        "proactive_compaction": True,
                        "observed_tokens": tokens,
                        "trigger_tokens": cfg["trigger_tokens"],
                    },
                })
            except Exception as exc:  # noqa: BLE001 - logging must never break compaction preflight
                _LOGGER.warning("Proactive compaction error log failed: %s", type(exc).__name__)
        return fastapi.responses.JSONResponse(outcome.body, status_code=outcome.status, headers=outcome.headers)

    def _failed(self, what: str, exc: BaseException) -> None:
        self._failures += 1
        self._last_error = f"{what}: {type(exc).__name__}"
        if self._failures >= self._fail_streak:
            self._off_until = self._clock() + self._cool_off_s
            _LOGGER.warning("offload paused for %.0fs after %d failures (%s: %s)",
                            self._cool_off_s, self._failures, what, type(exc).__name__)
        else:
            _LOGGER.warning("offload %s failed (%d/%d: %s)", what, self._failures, self._fail_streak,
                            type(exc).__name__)

    def _stage2_available(self) -> bool:
        if not self._classifier_route:
            return False
        decl, table = self._resolve_declaration()
        return bool(_healthy_candidates_for_route(
            self._classifier_route, route_table=table, health=self._health, declaration=decl))

    def _cost_gate(self, request: dict[str, Any], headers: Mapping[str, str] | None) -> str | None:
        """Skip heavy classification when the live primary route is free or no cheaper offload target exists."""
        decl, table = self._resolve_declaration()
        primary_route = str(request.get("model") or "")
        primary_healthy = _healthy_candidates_for_route(
            primary_route, route_table=table, health=self._health, declaration=decl)
        primary_species = ""
        primary_channel = ""
        if primary_healthy:
            primary_species, primary_channel = primary_healthy[0]
            if primary_channel in self._free_channels:
                return "active_primary_free_channel"
        offload_healthy = _healthy_candidates_for_route(
            self._offload_route, route_table=table, health=self._health, declaration=decl)
        if not offload_healthy:
            return "offload_pool_unavailable"
        if not primary_channel:
            return None
        est_tokens = max(1, estimate_tokens(request))
        sess = session_key(headers or {}, request)
        last_hit = self._last_primary_served(sess) if (sess and callable(self._last_primary_served)) else None
        primary_hot = bool(last_hit and last_hit[2].strip().lower() == primary_channel)
        eff_rate_fn = getattr(self._pricing, "effective_rate", None)
        primary_rate = eff_rate_fn(primary_species, est_tokens)[0] if (callable(eff_rate_fn) and primary_species) else None
        primary_hot_read = (
            (primary_rate.cache_read if primary_rate.cache_read is not None else primary_rate.input)
            if primary_rate is not None else None
        )
        for cand_species, cand_channel in offload_healthy:
            if cand_channel != primary_channel:
                return None
            # Same quota channel: only worthwhile when offload cold-write is strictly cheaper than primary hot-read.
            if callable(eff_rate_fn) and primary_hot_read is not None:
                cand_rate = eff_rate_fn(cand_species, est_tokens)[0]
                if cand_rate is not None:
                    cand_cold_write = cand_rate.cache_creation if cand_rate.cache_creation is not None else cand_rate.input
                    if cand_cold_write >= primary_hot_read:
                        continue
                    return None
            if primary_hot and est_tokens >= self._hot_cache_min_tokens:
                continue
            return None
        return "offload_not_cheaper_than_primary"

    def _probe_budget_fn(self) -> Callable[[], int | None]:
        offload_budget = self._budget_fn(self._offload_route)

        def current() -> int | None:
            b = offload_budget()
            cap = self._probe_budget_tokens
            if cap is None:
                return b
            if b is None:
                return cap
            return min(b, cap)

        return current

    def _ensure_handler(self) -> Callable[..., Awaitable[Any]] | None:
        now = self._clock()
        if self._disabled:
            return None
        if self._off_until > now:
            return None
        if self._off_until:
            self._off_until = 0.0
            self._failures = 0
            self._handler = None
            self._built_key = None
        decl, _ = self._resolve_declaration()
        features = self._features_record()
        key = (tuple(sorted((decl.get("routes") or {}).keys())),
               tuple(sorted(decl.get("premium_routes") or [])),
               (features or {}).get("verified_against", {}).get("sha256"),
               tuple((features or {}).get("stale") or ()),
               tuple((features or {}).get("fast_path") or ()))
        if self._handler is not None and self._built_key == key:
            return self._handler
        fast_route = self._fast_route_for(decl)
        try:
            config = R.Config(
                decl,
                classifier_route=self._classifier_route,
                classifier_measure=self._token_measure(self._classifier_route) if self._classifier_route else None,
                offload_route=self._offload_route,
                fast_path_route=fast_route,
                features=features,
                accept_client_features=self._accept_client_features,
                accept_auxiliary_features=self._accept_auxiliary_features,
                budget_tokens=self._budget_fn(self._offload_route),
                fast_path_budget_tokens=self._budget_fn(fast_route) if fast_route else None,
                probe_budget_tokens=self._probe_budget_fn(),
                route_gate=self._cost_gate,
                measure=self._token_measure(self._offload_route),
                measure_for_model=self._token_measure,
                carries_tool_result_images=self._carries_tool_result_images,
                human_guard=self._human_guard,
            )
            handler = RT.build_runner(
                config,
                pool=self._ensure_pool(),
                record=self._journal,
                decision_gate=self._gate_callable(),
                policy_getter=self._policy,
                hold_budget_s=self._hold_budget_s,
                on_exact_tokens=self._observe_main_tokens,
                apply=self._apply,
                shadow=self._shadow,
                shadow_tasks=self._shadow_tasks,
                require_stage1_for_stage2=self._require_stage1_for_stage2,
                max_stage2_probe_bytes=self._max_stage2_probe_bytes,
                stage2_breaker=self._stage2_breaker,
                stage2_available=self._stage2_available,
            )
        except Exception as exc:  # noqa: BLE001
            self._failed("build", exc)
            return None
        self._handler = handler
        self._built_key = key
        return handler

    async def handle(
        self,
        *,
        payload: dict[str, Any],
        headers: Mapping[str, str],
        body_bytes: int,
        run_route: RunRoute,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> fastapi.Response | None:
        """Run compaction preflight and offload classification/handoff around ``/v1/messages``.

        Returns ``None`` to let the caller continue with its normal route loop, or a
        ``fastapi.Response`` when the request was already answered (preflight compaction, handoff,
        or client disconnect 499).
        """
        compact = self._compaction_preflight(payload, headers, body_bytes)
        if compact is not None:
            return compact
        handler = self._ensure_handler()
        if handler is None:
            return None
        try:
            response = await handler(
                payload, headers, body_bytes, run_route,
                is_disconnected=is_disconnected, passthrough_when_kept=True)
        except ClientDisconnect:
            return fastapi.Response(status_code=499)
        except Exception as exc:  # noqa: BLE001 - a bug here must never fail a request
            self._failed("wrapper", exc)
            return None
        self._failures = 0
        return response

    def view(self) -> dict[str, Any]:
        """``/__routes`` ``offload`` status view (content-free)."""
        now = self._clock()
        if self._disabled:
            state = "not_configured"
        elif self._off_until > now:
            state = "cooling_off"
        else:
            state = "on" if self._handler is not None else "not_built_yet"
        return {
            "state": state,
            "consecutive_failures": self._failures,
            "off_for_s": max(0, round(self._off_until - now)) if self._off_until > now else 0,
            "last_error": self._last_error,
            "token_count_paths": dict(self._count_paths),
            "apply": self._apply,
            "offload_route": self._offload_route,
            "classifier_route": self._classifier_route,
            "journal": self._journal.persistence_status(),
            "stage2_breaker": self._stage2_breaker.view(),
            "probe_budget_tokens": self._probe_budget_tokens,
            "per_candidate_probe_retrim": True,
            "free_channels": sorted(self._free_channels),
            "wiring": VERSION,
        }

    def pool_view(self) -> dict[str, Any]:
        """``/__routes`` ``preparation_pool`` status view."""
        shadow_active = sum(1 for task in self._shadow_tasks if not task.done())
        if self._pool is not None:
            status = dict(self._pool.status())
            status["active"] = int(status.get("active", 0)) + shadow_active
            status["shadow_active"] = shadow_active
            return status
        return {"state": "not_started", "pending": 0, "active": shadow_active,
                "shadow_active": shadow_active,
                "workers": self._prep_workers, "capacity": self._prep_workers + self._prep_queue}

    async def start(self) -> None:
        """Prepare the bounded preparation pool and validate initial config without blocking the loop."""
        if not self._disabled:
            await asyncio.to_thread(self._ensure_handler)

    async def stop(self, timeout: float = 3.0) -> None:
        """Stop pool admission, drain or cancel shadow tasks, and drain the decision journal within ``timeout`` seconds."""
        pending = [task for task in list(self._shadow_tasks) if not task.done()]
        if pending:
            _, still_pending = await asyncio.wait(pending, timeout=max(0.0, float(timeout)))
            if still_pending:
                for task in still_pending:
                    task.cancel()
                await asyncio.gather(*still_pending, return_exceptions=True)
        pool = self._pool
        if pool is not None:
            await asyncio.to_thread(pool.close)
        if not await asyncio.to_thread(self._journal.close, timeout):
            _LOGGER.warning("offload decision journal did not drain within %.1fs", timeout)
