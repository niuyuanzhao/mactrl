"""Operator endpoints for the model page: routes, health clears, upstream catalog and CPA cooldowns.

The gateway is the only component that talks to the upstream proxy (CPA); the model page
reads these read-only relays instead. ``/__routes/clear`` is the only mutating endpoint
and it only resets local cooldown state. ``/__catalog`` takes thinking capabilities from CPA
model definitions first, then from declared bridge model lists, then from models.dev.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from mpcore.credentials import SecretValue
from mpcore.http_guard import EgressPolicy, resolve_egress_url
from starlette.concurrency import run_in_threadpool

from .agy_safety_sentinel import GUARDED_CHANNEL
from .catalog_sources import BridgeCatalogs, CatalogFetchError, ClientFactory, get_json
from .config import CLIENT_EFFORT_TIERS, DIRECT_PREFIX_PROVIDER, GatewayConfigLoader, member_enabled, species_of
from .context import COMPACTION_DEFAULTS, context_references, context_species
from .health import META_KEYS, SCHEMA_VERSION, HealthStateError, HealthStore
from .routing import RouteRunner
from .turnguard import MARKERS

CATALOG_CHANNELS = ("claude", "gemini", "vertex", "aistudio", "gemini-web", "kimi", "antigravity", "xai", "codex")
EFFORT_LEVELS = (
    {"id": "none", "budget": 0, "label": "off"}, {"id": "minimal", "budget": 512, "label": "minimal"},
    {"id": "low", "budget": 1024, "label": "low"}, {"id": "medium", "budget": 8192, "label": "medium"},
    {"id": "high", "budget": 24576, "label": "high"}, {"id": "xhigh", "budget": 32768, "label": "x-high"},
    {"id": "max", "budget": None, "label": "max"}, {"id": "auto", "budget": -1, "label": "auto"},
)
PREFIX_IMAGE = {"antigravity": True, "claude": True, "claude-api": True, "aistudio": True, "gemini-web": True,
                "vertex-api": True, "codex": True, "openai-api": True, "opencode": False}
_NO_STORE = {"Cache-Control": "no-store"}
# Catalog prefixes whose CPA model definitions are published under another channel name.
CATALOG_PREFIX_ALIASES = {"vertex-api": "vertex", "openai-api": "codex"}
_EFFORT_ORDER = {level["id"]: index for index, level in enumerate(EFFORT_LEVELS)}


def accepted_levels(caps: dict[tuple[str, str], Any], declared: Mapping[tuple[str, str], Sequence[str]]) -> None:
    """Narrow each model's thinking levels to those its CPA group accepts; fill unknown models from the group.

    A model's own source says which levels it has; the CPA group declaration says which ones CPA lets through
    (anything else is a 400, which the gateway treats as fatal). What can actually be chosen is the overlap.
    """
    for key, accepted in declared.items():
        allowed = sorted({level for level in accepted if level in _EFFORT_ORDER}, key=_EFFORT_ORDER.__getitem__)
        if not allowed:
            continue
        prefix, name = key
        alias = CATALOG_PREFIX_ALIASES.get(prefix)
        current = caps.get(key) or (caps.get((alias, name)) if alias else None)
        if current is None:
            caps[key] = {"thinking": True, "levels": allowed, "min": None, "max": None, "src": "cpa-group"}
            continue
        if not current.get("thinking") or not isinstance(current.get("levels"), list):
            continue
        overlap = [level for level in current["levels"] if level in allowed]
        if overlap != current["levels"]:
            caps[key] = {**current, "levels": overlap or allowed, "accepted_by": "cpa-group"}
_LOGGER = logging.getLogger(__name__)


class UpstreamManagement:
    """Read-only client for the upstream proxy's models list and management API."""

    def __init__(self, base_url: str, *, api_key: Callable[[], SecretValue | None] | None = None,
                 management_key: Callable[[], SecretValue | None] | None = None,
                 egress: EgressPolicy | None = None, timeout_s: float = 10.0,
                 client_factory: Callable[[], httpx.AsyncClient] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._management_key = management_key
        self._egress = egress or EgressPolicy()
        self._timeout_s = timeout_s
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout_s, trust_env=False,
                                                                             follow_redirects=False))

    @property
    def management_base(self) -> str:
        return self.base_url.rsplit("/v1", 1)[0]

    def has_management_key(self) -> bool:
        """Whether a management key resolves (never returns the key)."""
        return self._management_key is not None and bool(self._management_key())

    async def _get(self, url: str, secret: SecretValue | None) -> httpx.Response:
        decision = await run_in_threadpool(lambda: resolve_egress_url(url, policy=self._egress))
        if not decision.allowed:
            raise PermissionError("upstream_egress_denied")
        headers = {"Authorization": f"Bearer {secret.reveal()}"} if secret is not None else {}
        async with self._client_factory() as client:
            return await client.get(url, headers=headers)

    async def models(self) -> httpx.Response:
        """``GET <base>/models`` with the upstream API key."""
        return await self._get(f"{self.base_url}/models", self._api_key() if self._api_key else None)

    async def management(self, endpoint: str) -> httpx.Response:
        """``GET <management base>/v0/management/<endpoint>`` with the management key."""
        secret = self._management_key() if self._management_key else None
        if not secret:
            raise LookupError("cpa_missing_management_key")
        return await self._get(f"{self.management_base}/v0/management/{endpoint}", secret)


def _project_cooldowns(raw: Any) -> list[dict[str, Any]]:
    out = []
    for row in raw if isinstance(raw, list) else ():
        if not isinstance(row, Mapping) or row.get("scope") not in ("credential", "model"):
            continue
        model_key = row.get("model_key")
        if row["scope"] == "model" and not (isinstance(model_key, str) and model_key.strip()):
            continue
        try:
            remaining = max(0, int(row.get("remaining_seconds", 0)))
        except (TypeError, ValueError, OverflowError):
            continue
        reason = row.get("reason")
        out.append({"scope": row["scope"], "model_key": model_key if isinstance(model_key, str) else "",
                    "reason": reason if isinstance(reason, str) else "", "remaining_seconds": remaining})
    return out


def _normalize_model_key(model: str, channel: str) -> str:
    return species_of(model).casefold().removeprefix(f"{channel.casefold()}/").strip()


def build_admin_router(
    *, runner: RouteRunner, config_loader: GatewayConfigLoader, health: HealthStore,
    upstream: UpstreamManagement | None = None, plugins: Any = None, record_document: Any = None,
    data_dir: Path | None = None, extra_views: Callable[[], Mapping[str, Any]] | None = None,
    models_dev_url: str | None = None, egress: EgressPolicy | None = None,
    bridge_catalogs: BridgeCatalogs | None = None, catalog_client_factory: ClientFactory | None = None,
) -> APIRouter:
    """Router with ``/__routes``, ``/__routes/clear``, ``/__catalog``, ``/__cpa/cooldowns`` and ``/v1/models``."""
    router = APIRouter()

    def channel_of(candidate: str) -> str:
        return runner._channel_for(config_loader.table(), candidate)

    def upstream_of(candidate: str) -> str:
        resolved = config_loader.table().resolve(candidate)
        return resolved.upstream if resolved is not None else ""

    def context_view(classifier_route: str = "") -> dict[str, Any]:
        table = config_loader.table()
        overrides = runner.overrides.get() if runner.overrides is not None else None
        record = record_document.get() if record_document is not None else None
        out: dict[str, Any] = {}
        for members in table.members.values():
            for member in members:
                upstream = str(member["upstream"])
                name = species_of(upstream).replace("/", "-").replace("(", "-").replace(")", "").strip("-")
                if name in out:
                    continue
                key = context_species(upstream)
                spec = ((overrides or {}).get("overrides") or {}).get(key)
                out[name] = {"upstream": key, "budget": spec.get("input_budget") if isinstance(spec, Mapping) else None,
                             "override": spec if isinstance(spec, Mapping) else None,
                             "refs": context_references(record, key), "stats": dict(runner.context_stats.get(key) or {})}
        by_route: dict[str, dict[str, dict[str, Any]]] = {}
        for rname in table.route_order:
            is_cls_route = bool(classifier_route and rname == classifier_route)
            rmap: dict[str, dict[str, Any]] = {}
            for member in table.members.get(rname, []):
                key = species_of(str(member["upstream"])).replace("/", "-").replace("(", "-").replace(")", "").strip("-")
                spec = table.candidate_spec(rname, key)
                up = (spec.upstream or spec.model) if spec is not None else upstream_of(key)
                binfo = runner.describe_effective_budget(up, candidate=spec, internal_classifier=is_cls_route)
                rmap[key] = {
                    "route_input_budget": binfo["route_budget"],
                    "effective_budget": binfo["effective_budget"],
                    "effective_source": binfo["effective_source"],
                    "low_tier_threshold": binfo["low_tier_threshold"],
                    "low_tier_cap": binfo["low_tier_cap"],
                    "classifier_default": binfo["classifier_default"],
                }
            for spec in table.explicit.get(rname, []):
                up = spec.upstream or spec.model
                binfo = runner.describe_effective_budget(up, candidate=spec, internal_classifier=is_cls_route)
                rmap[spec.id] = {
                    "route_input_budget": binfo["route_budget"],
                    "effective_budget": binfo["effective_budget"],
                    "effective_source": binfo["effective_source"],
                    "low_tier_threshold": binfo["low_tier_threshold"],
                    "low_tier_cap": binfo["low_tier_cap"],
                    "classifier_default": binfo["classifier_default"],
                }
            if rmap:
                by_route[rname] = rmap
        for alias, target in table.aliases.items():
            if alias not in by_route and target in by_route:
                by_route[alias] = dict(by_route[target])
        files = {"overrides": runner.overrides.status() if runner.overrides is not None else {"configured": False},
                 "record": record_document.status() if record_document is not None else {"configured": False}}
        return {"files": files, "candidates": out, "by_route": by_route}

    def compaction_view() -> dict[str, Any]:
        config = runner.compaction_config()
        return {"available": True,
                "file": runner.compaction.status() if runner.compaction is not None else {"configured": False},
                "config": config, "defaults": COMPACTION_DEFAULTS,
                "ledger": runner.ledger.stats() if runner.ledger is not None else None,
                "request_classes": dict(runner.request_classes)}

    def routes_view() -> dict[str, Any]:
        table = config_loader.table()
        extra = dict(extra_views()) if extra_views is not None else {}
        classifier_route = str((extra.get("offload") or {}).get("classifier_route") or "").strip()
        routes: dict[str, list[dict[str, Any]]] = {}
        for name in table.route_order:
            entries = []
            for order, member in enumerate(table.members.get(name, []), start=1):
                key = species_of(str(member["upstream"])).replace("/", "-").replace("(", "-").replace(")", "").strip("-")
                entries.append({"model": key, "provider": str(member["provider"]), "order": order,
                                "channel": channel_of(key), "upstream": upstream_of(key),
                                "enabled": member_enabled(member)})
            for order, spec in enumerate(table.explicit.get(name, []), start=1):
                entries.append({"model": spec.id, "provider": spec.provider, "order": order, "channel": spec.channel,
                                "upstream": spec.upstream or spec.model, "enabled": spec.enabled})
            routes[name] = entries
        for alias, target in table.aliases.items():
            if alias not in routes and target in routes:
                routes[alias] = list(routes[target])
        settings = health.settings
        runner_status = runner.status()
        view: dict[str, Any] = {
            "upstream_base": table.base_url, "routes_yaml": str(config_loader.path), "routing_strategy": "ordered",
            "max_route_attempts": runner.settings.max_attempts, "cooldown_seconds": settings.base_cooldown,
            "soft_cooldown_seconds": settings.soft_cooldown, "rate_cooldown_seconds": settings.rate_cooldown,
            "aistudio_queue_guard": runner_status["aistudio_queue_guard"],
            "source_queue_guard": runner_status["source_queue_guard"],
            "cooldowns": health.cooldowns(), "channel_breakers": health.channel_breakers(),
            "unproven": health.unproven(),
            "exposed_models": table.visible_models(), "routes": routes, "fallbacks": dict(table.fallbacks),
            "fabricated_turn_guard": runner.settings.fabricated_turn_guard,
            "fabricated_turn_markers": len(MARKERS), "effort_routing": runner.settings.effort_routing,
            "effort_tiers": list(CLIENT_EFFORT_TIERS), "health_schema_version": SCHEMA_VERSION,
            "registry_models": len(table.index), "registry_covers_efforts": True, "registry_missing": [],
            "context": context_view(classifier_route), "compaction": compaction_view(),
            "fallback_markers": runner.markers.status(), "thinking_origin": runner.thinking.status(),
            "mid_system": dict(runner.mid_system), "health_persistence": health.persistence_status(),
            "agy_fail_closed": runner.settings.agy_fail_closed,
            "agy_features": {"version": "agy-features-v1", "loaded": False, "verified": False},
            "agy_safety_sentinel": {"available": False, "channel": GUARDED_CHANNEL,
                                    "config": {"version": 1, "enabled": False},
                                    "file": None, "runtime": None},
        }
        plugin_views = getattr(plugins, "routes_views", None)
        if callable(plugin_views):
            view.update(plugin_views())
        if extra:
            view.update(extra)
        harness = dict(view.get("harness_translator") or {"enabled": False, "state": "disabled"})
        harness.update(runner.agy_audit_status(), agy_features=view["agy_features"])
        harness["stats"] = {**harness.get("stats", {}), "fail_closed_skips": harness["fail_closed_skips"]}
        view["harness"] = view["harness_translator"] = harness
        return view

    @router.get("/__routes")
    async def routes() -> JSONResponse:
        return JSONResponse(await run_in_threadpool(routes_view))

    @router.api_route("/__routes/clear", methods=["GET", "POST"])
    async def clear(request: Request) -> JSONResponse:
        def invalid(error: str, **details: Any) -> JSONResponse:
            return JSONResponse({"ok": False, "error": error, **details}, status_code=400)

        post_scopes = {"model", "models", "channel", "all"}
        get_scopes = {"model", "route", "all"}
        scopes = post_scopes | get_scopes
        params = [(k, v) for k, v in request.query_params.multi_items() if k in scopes]
        if request.method == "POST":
            try:
                payload = json.loads(await request.body())
            except (ValueError, RecursionError):
                return invalid("invalid_scope")
            if not isinstance(payload, dict):
                return invalid("invalid_scope")
            if len(payload.keys() & scopes) + len(params) > 1:
                return invalid("ambiguous_scope")
            if params or len(payload) != 1 or not payload.keys() <= post_scopes:
                return invalid("invalid_scope")
            kind, value = next(iter(payload.items()))
        else:
            if len(params) > 1:
                return invalid("ambiguous_scope")
            if not params or params[0][0] not in get_scopes:
                return invalid("invalid_scope")
            kind, value = params[0]
            if kind == "all":
                value = value in {"1", "true", "yes", "on"}
        table = config_loader.table()
        release: set[str] | None = None
        targets: list[str] | None
        if kind in {"model", "models"}:
            targets = [value] if kind == "model" else value
            if not (isinstance(targets, list) and 1 <= len(targets) <= 128
                    and all(isinstance(c, str) and c.strip() for c in targets)):
                return invalid("invalid_scope")
            if health.persistence_status().get("read_error"):
                return JSONResponse({"ok": False, "error": "health_state_unavailable"}, status_code=503)
            known = (table.all_route_candidates() | health.known_candidates()) - set(META_KEYS)
            unknown = sorted(set(targets) - known)
            if unknown:
                return invalid("unknown_candidate", unknown=unknown)
        elif kind == "route":
            if not table.is_route(value) and value not in table.fallbacks:
                return invalid("unknown_route")
            targets = [cand for _, cand in table.expand(value)]
        elif kind == "channel":
            if not isinstance(value, str) or not value.strip():
                return invalid("invalid_scope")
            if health.persistence_status().get("read_error"):
                return JSONResponse({"ok": False, "error": "health_state_unavailable"}, status_code=503)
            if value not in health.channel_breakers():
                return invalid("unknown_channel")
            targets, release = [], {value}
        else:
            if value is not True:
                return invalid("invalid_scope")
            targets = None
        try:
            result = await run_in_threadpool(lambda: health.clear(targets, release_channels=release))
        except HealthStateError:
            return JSONResponse({"ok": False, "error": "health_state_unavailable"}, status_code=503)
        breakers = health.channel_breakers()
        return JSONResponse({"ok": True, "scope": {kind: value}, **result, "cooldowns": health.cooldowns(),
                             "channel_breakers": breakers,
                             "still_channel_blocked": [c for c in result["cleared"] if channel_of(c) in breakers]})

    async def management_json(endpoint: str) -> Any:
        assert upstream is not None
        response = await upstream.management(endpoint)
        if response.status_code != 200:
            raise RuntimeError(f"cpa_{response.status_code}")
        return response.json()

    async def models_dev_caps() -> dict[tuple[str, str], Any]:
        if not models_dev_url or data_dir is None:
            return {}
        path = data_dir / "models_dev.json"

        def read_cache(fresh_only: bool) -> Any:
            try:
                if fresh_only and time.time() - path.stat().st_mtime >= 24 * 3600:
                    return None
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None

        raw = await run_in_threadpool(read_cache, True)
        if raw is None:
            try:
                effective_egress = egress or (getattr(upstream, "_egress", None) if upstream is not None else None) or EgressPolicy()
                raw = await get_json(models_dev_url, egress=effective_egress, timeout_s=10.0,
                                     client_factory=catalog_client_factory)
                from mpcore.fs import write_file_locked  # noqa: PLC0415
                await run_in_threadpool(lambda: write_file_locked(
                    path, json.dumps(raw).encode("utf-8"), mode="atomic", file_mode=0o600))
            except CatalogFetchError:
                raw = None
            except OSError as exc:
                _LOGGER.warning("models.dev cache write failed: %s", type(exc).__name__)
        if raw is None:
            raw = await run_in_threadpool(read_cache, False)
        out: dict[tuple[str, str], Any] = {}
        for provider_key in ("opencode", "opencode-go"):
            for model_id, info in ((raw or {}).get(provider_key) or {}).get("models", {}).items():
                key = ("opencode", str(model_id))
                if not isinstance(info, Mapping) or key in out:
                    continue
                if not info.get("reasoning"):
                    out[key] = {"thinking": False, "src": "models.dev"}
                    continue
                levels = low = high = None
                for option in info.get("reasoning_options") or []:
                    if isinstance(option, Mapping) and option.get("type") == "effort" and option.get("values"):
                        levels = [str(v) for v in option["values"]]
                    elif isinstance(option, Mapping) and option.get("type") == "budget_tokens":
                        low, high = option.get("min"), option.get("max")
                out[key] = {"thinking": True, "levels": levels, "min": low, "max": high, "src": "models.dev"}
        return out

    async def cpa_group_levels() -> dict[tuple[str, str], list[str]]:
        """Thinking levels each CPA provider group declares per model (CPA answers 400 for any other level)."""
        try:
            block = await management_json("claude-api-key")
        except (RuntimeError, LookupError, PermissionError, httpx.HTTPError, ValueError):
            return {}
        groups = block.get("claude-api-key") if isinstance(block, Mapping) else block
        declared: dict[tuple[str, str], list[str]] = {}
        for group in groups if isinstance(groups, list) else []:
            prefix = group.get("prefix") if isinstance(group, Mapping) else None
            if not isinstance(prefix, str) or not prefix:
                continue
            for model in group.get("models") or []:
                thinking = model.get("thinking") if isinstance(model, Mapping) else None
                levels = thinking.get("levels") if isinstance(thinking, Mapping) else None
                if not isinstance(levels, list) or not levels:
                    continue
                for name in (model.get("alias"), model.get("name")):
                    if isinstance(name, str) and name:
                        declared[(prefix, name)] = [str(level) for level in levels]
        return declared

    @router.get("/__catalog")
    async def catalog() -> JSONResponse:
        if upstream is None:
            return JSONResponse({"error": "cpa_unconfigured"}, status_code=503)
        caps: dict[tuple[str, str], Any] = {}
        if upstream.has_management_key():
            for channel in CATALOG_CHANNELS:
                try:
                    block = await management_json(f"model-definitions/{channel}")
                except (RuntimeError, LookupError, PermissionError, httpx.HTTPError, ValueError):
                    continue
                entries = block.get("models") if isinstance(block, Mapping) else block
                if isinstance(entries, Mapping):
                    entries = list(entries.values())
                for info in entries or []:
                    if not isinstance(info, Mapping) or not (info.get("id") or info.get("name")):
                        continue
                    key = (channel, str(info.get("id") or info.get("name")))
                    thinking = info.get("thinking")
                    caps[key] = ({"thinking": False, "src": "cpa"} if not thinking else {
                        "thinking": True, "levels": thinking.get("levels") or None, "min": thinking.get("min"),
                        "max": thinking.get("max"), "zero_allowed": thinking.get("zero_allowed"), "src": "cpa"})
                    if channel == "claude":
                        caps.setdefault(("claude-api", key[1]), caps[key])
        cpa_answered = bool(caps)
        bridge_view: dict[str, Any] | None = None
        if bridge_catalogs is not None:
            bridge_caps, bridge_view = await bridge_catalogs.caps([level["id"] for level in EFFORT_LEVELS])
            for key, value in bridge_caps.items():
                caps.setdefault(key, value)
        if cpa_answered:
            for key, value in (await models_dev_caps()).items():
                caps.setdefault(key, value)
        if upstream.has_management_key():
            accepted_levels(caps, await cpa_group_levels())
        try:
            response = await upstream.models()
        except (httpx.HTTPError, PermissionError) as exc:
            return JSONResponse({"error": "cpa_unreachable", "detail": type(exc).__name__}, status_code=503)
        if response.status_code != 200:
            return JSONResponse({"error": f"cpa_http_{response.status_code}"}, status_code=503)
        try:
            raw = response.json().get("data") or []
        except (ValueError, AttributeError):
            return JSONResponse({"error": "cpa_bad_response"}, status_code=503)
        models = []
        for item in raw:
            model_id = str(item.get("id") or "") if isinstance(item, Mapping) else ""
            if "/" not in model_id:
                continue
            prefix, bare = model_id.split("/", 1)
            alias = CATALOG_PREFIX_ALIASES.get(prefix)
            models.append({"id": model_id, "prefix": prefix, "owned_by": item.get("owned_by"),
                           "provider": DIRECT_PREFIX_PROVIDER.get(prefix, ""), "image": PREFIX_IMAGE.get(prefix, False),
                           "caps": caps.get((prefix, bare)) or caps.get((alias, bare))})
        models.sort(key=lambda m: m["id"])
        table = config_loader.table()
        raw_routes: dict[str, list[dict[str, Any]]] = {}
        source_members = getattr(table, "raw_members", None) or table.members
        for name, members in source_members.items():
            raw_routes[name] = [
                {
                    "upstream": str(m["upstream"]), "provider": str(m.get("provider") or ""),
                    "image": m.get("image"), "efforts": m.get("efforts"),
                    **({"input_budget": m["input_budget"]}
                       if isinstance(m.get("input_budget"), int) and not isinstance(m.get("input_budget"), bool)
                       and m["input_budget"] > 0 else {}),
                    **({} if member_enabled(m) else {"enabled": False}),
                }
                for m in members if isinstance(m, Mapping) and m.get("upstream")
            ]
        return JSONResponse({"models": models, "efforts": list(EFFORT_LEVELS), "tiers": list(CLIENT_EFFORT_TIERS),
                             "providers": ["gemini", "openai", "anthropic"], "raw_routes": raw_routes,
                             **({"bridge_catalogs": bridge_view} if bridge_view is not None else {})})

    @router.get("/__cpa/cooldowns")
    async def cpa_cooldowns() -> JSONResponse:
        if upstream is None:
            return JSONResponse({"available": False, "error": "cpa_unconfigured"}, headers=_NO_STORE)
        try:
            data = await management_json("auth-files")
        except LookupError:
            return JSONResponse({"available": False, "error": "cpa_missing_management_key"}, headers=_NO_STORE)
        except RuntimeError as exc:
            return JSONResponse({"available": False, "error": str(exc)}, headers=_NO_STORE)
        except (httpx.TimeoutException, TimeoutError):
            return JSONResponse({"available": False, "error": "cpa_timeout"}, headers=_NO_STORE)
        except (httpx.HTTPError, PermissionError):
            return JSONResponse({"available": False, "error": "cpa_unreachable"}, headers=_NO_STORE)
        except ValueError:
            return JSONResponse({"available": False, "error": "cpa_invalid_response"}, headers=_NO_STORE)
        files = data.get("files") if isinstance(data, Mapping) else None
        if not isinstance(files, list):
            return JSONResponse({"available": False, "error": "cpa_invalid_response"}, headers=_NO_STORE)
        table = config_loader.table()
        by_channel: dict[str, dict[str, str]] = {}
        for candidate in sorted(table.all_route_candidates()):
            channel = channel_of(candidate)
            if channel:
                by_channel.setdefault(channel, {})[candidate] = _normalize_model_key(upstream_of(candidate), channel)
        credentials: list[dict[str, Any]] = []
        by_candidate: dict[str, list[dict[str, Any]]] = {}
        unknown: set[str] = set()
        for entry in files:
            if not isinstance(entry, Mapping) or not isinstance(entry.get("auth_index"), str) or not entry["auth_index"]:
                continue
            auth_index = entry["auth_index"]
            provider = next((v for k in ("type", "provider") if isinstance(v := entry.get(k), str) and v), "")
            raw_cooldowns = entry.get("cooldowns")
            if not isinstance(raw_cooldowns, list):
                if provider and entry.get("disabled") is not True:
                    unknown.add(provider.casefold())
                continue
            cooldowns = _project_cooldowns(raw_cooldowns)
            if not cooldowns:
                continue
            label = f"{provider}#{hashlib.sha256(auth_index.encode('utf-8')).hexdigest()[:6]}"
            credentials.append({"auth_index": auth_index, "provider": provider, "label": label,
                                "disabled": entry.get("disabled") is True, "cooldowns": cooldowns})
            models = sorted({row["model_key"] for row in cooldowns if row["scope"] == "model"})
            for row in cooldowns:
                model = _normalize_model_key(row["model_key"], provider)
                for candidate, upstream_model in by_channel.get(provider.casefold(), {}).items():
                    if row["scope"] == "credential" or (model and model == upstream_model):
                        by_candidate.setdefault(candidate, []).append(
                            {"auth_index": auth_index, "label": label, **row, "credential_models": models})
        return JSONResponse({"available": True, "observed_at": int(time.time()), "credentials": credentials,
                             "by_candidate": by_candidate, "unknown_channels": sorted(unknown)}, headers=_NO_STORE)

    @router.get("/v1/models")
    async def list_models() -> JSONResponse:
        now = int(time.time())
        table = await run_in_threadpool(config_loader.table)
        return JSONResponse({"object": "list", "data": [
            {"id": model, "object": "model", "created": now, "owned_by": "local-route-shim"}
            for model in table.visible_models()]})

    return router
