"""Runnable ``python -m mpgateway`` ASGI server entrypoint."""

from __future__ import annotations

import argparse
import json
import logging
import secrets
import os
import re
import sys
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import fields as dataclass_fields
from pathlib import Path
from typing import Any

import uvicorn
from anyio import to_thread
from fastapi import APIRouter, FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.http_guard import EgressPolicy, ResolverFn

from .admin import UpstreamManagement, build_admin_router
from .admission import AdmissionBarrier
from .app import create_gateway_app, outcome_response
from .automode_bridge import DEFAULT_YOLONOT_BINARY, INTERNAL_PREFIX, build_automode_router
from .catalog_sources import BridgeCatalogs, bridge_catalogs_document
from .client_gate import ClientBaseline
from .config import CandidateSpec, GatewayConfigLoader, NATIVE_CLAUDE_SOURCES
from .context import CompactionLedger, compaction_document, overrides_document, record_document
from .thought_signatures import ThoughtSignatureStore, is_antigravity_model
from .executor import GatewayExecutor
from .failures import from_http
from .health import CooldownSettings, HealthStore
from .bifrost_logs import BifrostLogSink
from .hygiene import DataDirSweeper, MallocTrimMiddleware, PeriodicJob
from .perf_api import PerfQueryPool, build_perf_router
from .perf_pg import PerfMaintenance, PostgresPerfStore, postgres_connect_factory
from .pricing import PricingTable
from .release_api import LIFECYCLE_PREFIX, WorkerGenerationMiddleware, build_release_router
from .plugins import GatewayPluginBundle, SafetySentinelPlugin, load_plugin_bundle
from .provenance import FallbackMarkers, ThinkingOrigin
from .providers import ProviderRequest, build_default_provider_registry, request_url
from .routing import InboundRequest, RouteRunner, RouteSettings
from .telemetry import BoundedTelemetrySink
from .transport import HttpxUpstreamTransport

_DEFAULT_ADMIN_TOKEN_ENV = "MPGATEWAY_ADMIN_TOKEN"
_POSIX_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LOGGER = logging.getLogger(__name__)
SETTINGS_FILES = {
    "agy_safety_policy_path": "agy-safety-policy.json",
    "client_baseline_path": "claude-baseline.json",
    "claude_features_path": "claude-code-features.json",
    "agy_features_path": "agy-features.json",
    "codex_features_path": "codex-features.json",
    "model_context_path": "model-context.json",
    "context_overrides_path": "model-context-overrides.json",
    "compaction_policy_path": "compaction.json",
    "decision_policy_path": "decision-policy.json",
    "subagent_policy_path": "subagent-policy.json",
    "bridge_catalogs_path": "bridge-catalogs.json",
}


def _parse_dsn_ref(spec: str) -> SecretRef:
    """Parse a non-secret reference locator (env:<VAR> or file:<PATH>) into a hardened SecretRef."""
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("PostgreSQL DSN reference must be nonempty.")
    if cleaned.startswith("file:"):
        path = cleaned.removeprefix("file:").strip()
        if not path:
            raise ValueError("PostgreSQL DSN file reference requires a path.")
        return SecretRef(name="perf_pg_dsn", source="plain_file", location=path, require_mode_0600=True)
    var = cleaned.removeprefix("env:").strip()
    if "://" in var or "=" in var or any(ch.isspace() for ch in var):
        raise ValueError("Pass an env var name or 'file:/path' reference, never a plaintext DSN in argv.")
    if not _POSIX_ENV_VAR_RE.fullmatch(var):
        raise ValueError("PostgreSQL DSN env reference requires a valid POSIX environment variable name.")
    return SecretRef(name=var, source="env", location=var)


def _build_pg_store_from_ref(broker: CredentialBroker, dsn_ref: SecretRef) -> PostgresPerfStore:
    """Construct a PostgresPerfStore over a brokered DSN; an unreachable database degrades instead of failing startup."""
    if broker.resolve(dsn_ref) is None:
        raise PermissionError(f"PostgreSQL DSN reference {dsn_ref.name!r} is unavailable.")
    store = PostgresPerfStore(postgres_connect_factory(
        broker, dsn_ref, statement_timeout_ms=3_000, lock_timeout_ms=1_000, keepalives=True,
    ))
    if not store.try_ensure_schema():
        _LOGGER.warning("PostgreSQL perf store unavailable at startup; retrying in the maintenance job.")
    return store


def _canonical_file_location(location: str) -> str:
    return os.path.realpath(os.path.expanduser(location))


def _parse_allowed_upstream_hosts(cli_hosts: Sequence[str] | None, env_raw: str | None) -> frozenset[str]:
    raw_items: list[str] = list(cli_hosts) if cli_hosts is not None else ([env_raw] if env_raw else [])
    return frozenset(part.strip() for item in raw_items for part in item.split(",") if part.strip())


def _env_ref(name: str) -> SecretRef:
    if not _POSIX_ENV_VAR_RE.fullmatch(name):
        raise ValueError("Credential references must be POSIX environment variable names.")
    return SecretRef(name=name, source="env", location=name)


def _load_secret_refs(
    config_loader: GatewayConfigLoader, extra_refs: Mapping[str, SecretRef] | None, *,
    forbidden_names: frozenset[str], forbidden_paths: frozenset[str] = frozenset(),
) -> dict[str, SecretRef]:
    refs: dict[str, SecretRef] = {}
    for ref_name in sorted(config_loader.secret_ref_names()):
        if ref_name not in forbidden_names:
            refs[ref_name] = SecretRef(name=ref_name, source="env", location=ref_name)
    for name, ref in (extra_refs or {}).items():
        if name in forbidden_names or (ref.source == "env" and ref.location in forbidden_names):
            raise PermissionError("Reserved gateway credential reference cannot be used as an upstream secret.")
        if ref.source == "plain_file" and forbidden_paths and _canonical_file_location(ref.location) in forbidden_paths:
            raise PermissionError("Reserved gateway credential reference cannot be used as an upstream secret.")
        refs[name] = ref
    return refs


def _resolve_admin_token(broker: CredentialBroker, admin_token_env: str | None,
                         admin_token: SecretValue | None) -> SecretValue | None:
    if admin_token is not None:
        return admin_token
    if not admin_token_env:
        return None
    return broker.resolve(SecretRef(name=admin_token_env, source="env", location=admin_token_env))


_APP_LEASED_PATHS = frozenset({"/v1/messages", "/v1/chat/completions", "/v1/responses", "/v1/messages/count_tokens"})
_ALWAYS_OPTIONAL_SETTINGS = frozenset({"agy_safety_policy_path"})
_INBOUND_FIELDS = frozenset(f.name for f in dataclass_fields(InboundRequest))
_MIDDLEWARE_TRACKED_PREFIXES = (
    "/api/auto-mode-bridge",
    "/v1/systemone",
    "/v1/messages/evaluate_safeguards",
)


def _env_str(*names: str, default: str = "") -> str:
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip() != "":
            return value.strip()
    return default


def _env_int(*names: str, default: int, low: int | None = None, high: int | None = None) -> int:
    raw = _env_str(*names)
    if not raw:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError:
            value = default
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _env_float(*names: str, default: float, low: float | None = None) -> float:
    raw = _env_str(*names)
    if not raw:
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            value = default
    if low is not None:
        value = max(low, value)
    return value


def _env_bool(*names: str, default: bool) -> bool:
    raw = _env_str(*names)
    if not raw:
        return default
    return raw.lower() not in {"0", "false", "no", "off"}


class AdmissionTrackingMiddleware:
    """Acquire an ``AdmissionBarrier`` lease for auxiliary routes not leased by ``app.py``.

    ``app.py`` already acquires its own admission lease for ``/v1/messages``,
    ``/v1/chat/completions``, ``/v1/responses``, ``/v1/messages/count_tokens``, and the
    catch-all upstream fallback ``/{path:path}``. This middleware only acquires a lease for
    auxiliary plugin endpoints mounted outside ``app.py`` (``/api/auto-mode-bridge``,
    ``/v1/systemone``, ``/v1/messages/evaluate_safeguards``) so no route ever double-acquires
    a lease and self-503s at ``max_inflight=1``.
    """

    def __init__(self, app: ASGIApp, barrier: AdmissionBarrier) -> None:
        self._app = app
        self._barrier = barrier

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        path = scope.get("path", "")
        if (
            path in _APP_LEASED_PATHS
            or path == "/health"
            or path == LIFECYCLE_PREFIX
            or path.startswith(LIFECYCLE_PREFIX + "/")
            or path.startswith("/admin/")
            or path == INTERNAL_PREFIX
            or path.startswith(INTERNAL_PREFIX + "/")
            or not any(path == p or path.startswith(p + "/") for p in _MIDDLEWARE_TRACKED_PREFIXES)
        ):
            await self._app(scope, receive, send)
            return
        lease = self._barrier.try_enter(path)
        if lease is None:
            body = json.dumps({"type": "error", "error": {"type": "service_unavailable",
                                                          "code": "admission_unavailable"}}).encode("utf-8")
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"retry-after", b"5")]})
            await send({"type": "http.response.body", "body": body})
            return
        try:
            await self._app(scope, receive, send)
        finally:
            self._barrier.release(lease.lease_id)


def _decision_ref(env_name: str, file_env: str, state_dir: Path | None, filename: str) -> SecretRef | None:
    """Decision-tier credential: the variable when set, else the ``*_FILE`` path, else a file in the data dir."""
    if os.environ.get(env_name):
        return SecretRef(name=env_name, source="env", location=env_name)
    location = os.environ.get(file_env) or (str(state_dir / filename) if state_dir is not None else None)
    if location is None:
        return None
    strict_mode = _env_bool("MPGATEWAY_DECISION_KEY_REQUIRE_0600", default=True)
    return SecretRef(
        name=env_name.lower(),
        source="plain_file",
        location=location,
        require_mode_0600=strict_mode,
        tighten_mode_0600=strict_mode,
    )


def resolve_settings_paths(settings_dir: Path | str | None, explicit: Mapping[str, Path | str | None]
                           ) -> dict[str, Path | None]:
    """Explicit per-file paths win; otherwise use the legacy file name inside ``settings_dir`` when present."""
    out: dict[str, Path | None] = {}
    for key, filename in SETTINGS_FILES.items():
        value = explicit.get(key)
        if value is not None:
            out[key] = Path(value)
        elif settings_dir is not None and (key in _ALWAYS_OPTIONAL_SETTINGS or (Path(settings_dir) / filename).exists()):
            out[key] = Path(settings_dir) / filename
        else:
            out[key] = None
    return out


def _sync_counter(broker: CredentialBroker, base_url: str, secret_ref_name: str | None,
                  thinking: ThinkingOrigin, egress: EgressPolicy) -> Any:
    """Synchronous token counter for offload preparation worker threads (egress-checked)."""
    import httpx
    from mpcore.http_guard import resolve_egress_url
    from mpgateway_offload.prep_pool import remaining

    def count(species: str, payload: Mapping[str, Any]) -> int | None:
        # No verified token counter accepts an uncompiled Antigravity request.
        if is_antigravity_model(species):
            return None
        channel = species.split("/", 1)[0].strip().lower() if "/" in species else "default"
        is_gemini_count = "contents" in payload or channel == "gemini"
        body = dict(payload)
        if is_gemini_count:
            trimmed = base_url.rstrip("/")
            base_root = trimmed[:-3] if trimmed.endswith("/v1") else trimmed
            url = f"{base_root}/v1beta/models/{species}:countTokens"
            field = "totalTokens"
        else:
            if channel in NATIVE_CLAUDE_SOURCES:
                body, _ = thinking.for_native_claude(body)
            else:
                body, _ = thinking.without_unframed(body)
            url = request_url(base_url, "anthropic") + "/count_tokens"
            field = "input_tokens"
        decision = resolve_egress_url(url, policy=egress)
        if not decision.allowed:
            return None
        headers = {"Content-Type": "application/json"}
        if secret_ref_name:
            secret = broker.resolve(_env_ref(secret_ref_name))
            if secret is not None:
                headers["Authorization"] = f"Bearer {secret.reveal()}"
                headers["x-api-key"] = secret.reveal()
        timeout_s = remaining(8.0)
        if timeout_s <= 0:
            return None
        try:
            with httpx.Client(timeout=httpx.Timeout(timeout_s, connect=min(5.0, timeout_s)),
                              trust_env=False, follow_redirects=False) as client:
                resp = client.post(url, headers=headers, json=body)
            if resp.status_code != 200:
                return None
            value = resp.json().get(field)
            return value if isinstance(value, int) and not isinstance(value, bool) else None
        except Exception:  # noqa: BLE001
            return None

    return count


def _counter(transport: HttpxUpstreamTransport, base_url: str, secret_ref_name: str | None,
             thinking: ThinkingOrigin, broker: CredentialBroker | None = None) -> Any:
    async def count(species: str, payload: dict[str, Any]) -> int | None:
        # No verified token counter accepts an uncompiled Antigravity request.
        if is_antigravity_model(species):
            return None
        channel = species.split("/", 1)[0].strip().lower() if "/" in species else "default"
        if channel in NATIVE_CLAUDE_SOURCES:
            payload, _ = thinking.for_native_claude(payload)
        else:
            payload, _ = thinking.without_unframed(payload)
        candidate = CandidateSpec(id="count-tokens", provider="anthropic", model=species, base_url=base_url,
                                  channel=channel, upstream=species, secret_ref_name=secret_ref_name)
        url = request_url(base_url, "anthropic") + "/count_tokens"
        headers: dict[str, str] = {}
        if secret_ref_name and broker is not None:
            secret = broker.resolve(_env_ref(secret_ref_name))
            if secret is not None:
                raw_key = secret.reveal()
                headers["Authorization"] = f"Bearer {raw_key}"
                headers["x-api-key"] = raw_key
        req = ProviderRequest(url=url, headers=headers, body=payload, dialect="anthropic", candidate_id=candidate.id)
        with transport.candidate_scope("count-tokens", candidate):
            response = await transport.send_json(req, 20.0)
        if response.status_code != 200 or from_http(response.status_code, response.body, response.headers):
            return None
        value = json.loads(response.body).get("input_tokens")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return count


def build_runtime_app(
    routes_path: Path | str,
    *,
    allow_private_upstreams: bool = False,
    allowed_upstream_hosts: frozenset[str] = frozenset(),
    credential_broker: CredentialBroker | None = None,
    secret_refs: Mapping[str, SecretRef] | None = None,
    admin_token: SecretValue | None = None,
    admin_token_env: str | None = _DEFAULT_ADMIN_TOKEN_ENV,
    worker_generation: str | None = None,
    max_inflight: int = 256,
    connect_timeout_s: float = 30.0,
    read_timeout_s: float = 660.0,
    resolver: ResolverFn | None = None,
    perf_pg_store: PostgresPerfStore | None = None,
    perf_pg_dsn_ref: SecretRef | None = None,
    plugins: GatewayPluginBundle | None = None,
    enable_offload: bool = False,
    enable_harness: bool = False,
    offload_route: str | None = None,
    offload_classifier_route: str | None = None,
    offload_apply: bool = False,
    offload_hold_budget_s: float = 30.0,
    offload_prep_workers: int = 4,
    offload_prep_queue: int = 8,
    offload_accept_features: bool = False,
    offload_accept_auxiliary_features: bool = True,
    subagent_policy_path: Path | str | None = None,
    decision_policy_path: Path | str | None = None,
    compaction_policy_path: Path | str | None = None,
    context_overrides_path: Path | str | None = None,
    tool_name_map: Mapping[str, str] | None = None,
    upstream_base_url: str | None = None,
    upstream_key_env: str | None = None,
    data_dir: Path | str | None = None,
    settings_dir: Path | str | None = None,
    client_baseline_path: Path | str | None = None,
    model_context_path: Path | str | None = None,
    claude_features_path: Path | str | None = None,
    agy_features_path: Path | str | None = None,
    agy_safety_policy_path: Path | str | None = None,
    codex_features_path: Path | str | None = None,
    bridge_catalogs_path: Path | str | None = None,
    catalog_client_factory: Callable[[], Any] | None = None,
    cpa_management_key_env: str | None = None,
    route_settings: RouteSettings | None = None,
    log_sink: Any = None,
    models_dev_url: str | None = None,
    extra_routers: Sequence[APIRouter] = (),
    bifrost_pg_dsn_ref: SecretRef | None = None,
    pricing_db: Path | str | None = None,
    pricing_aliases: Mapping[str, str] | None = None,
    skip_log_upstream_prefixes: Sequence[str] = (),
    malloc_trim: bool | None = None,
    decision_client: Any = None,
    callback_base_url: str = "http://127.0.0.1:8081",
    yolonot_binary: str = DEFAULT_YOLONOT_BINARY,
    trusted_host_patterns: Sequence[str] = (),
    trusted_path_patterns: Sequence[str] = (),
) -> FastAPI:
    """Assemble the gateway: route table, persisted health and provenance, plugins, admin views and lifespan."""
    broker = credential_broker if credential_broker is not None else CredentialBroker()
    paths = resolve_settings_paths(settings_dir, {
        "client_baseline_path": client_baseline_path, "claude_features_path": claude_features_path,
        "agy_features_path": agy_features_path, "codex_features_path": codex_features_path,
        "model_context_path": model_context_path, "context_overrides_path": context_overrides_path,
        "compaction_policy_path": compaction_policy_path, "decision_policy_path": decision_policy_path,
        "subagent_policy_path": subagent_policy_path, "agy_safety_policy_path": agy_safety_policy_path,
        "bridge_catalogs_path": bridge_catalogs_path,
    })
    config_loader = GatewayConfigLoader(Path(routes_path), reload_policy="last_good",
                                        upstream_base_url=upstream_base_url,
                                        upstream_secret_ref_name=upstream_key_env)
    admin_names = frozenset(name for name in (_DEFAULT_ADMIN_TOKEN_ENV, admin_token_env, cpa_management_key_env) if name)
    forbidden_names = admin_names
    forbidden_paths: set[str] = set()
    if perf_pg_dsn_ref is not None:
        if perf_pg_dsn_ref.name in admin_names or (
                perf_pg_dsn_ref.source == "env" and perf_pg_dsn_ref.location in admin_names):
            raise PermissionError("Reserved gateway credential reference cannot be used for PostgreSQL DSN.")
        forbidden_names = forbidden_names | frozenset(
            n for n in (perf_pg_dsn_ref.name, perf_pg_dsn_ref.location if perf_pg_dsn_ref.source == "env" else None) if n)
        if perf_pg_dsn_ref.source == "plain_file":
            forbidden_paths.add(_canonical_file_location(perf_pg_dsn_ref.location))
    resolved_refs = _load_secret_refs(config_loader, secret_refs, forbidden_names=forbidden_names,
                                      forbidden_paths=frozenset(forbidden_paths))
    egress = EgressPolicy(allow_private=allow_private_upstreams, allowed_hosts=frozenset(allowed_upstream_hosts))
    transport = HttpxUpstreamTransport(
        broker, egress_policy=egress, resolver=resolver, secret_refs=resolved_refs,
        forbidden_secret_names=forbidden_names, connect_timeout_s=connect_timeout_s, read_timeout_s=read_timeout_s,
    )
    pg_store = perf_pg_store
    if pg_store is None and perf_pg_dsn_ref is not None:
        pg_store = _build_pg_store_from_ref(broker, perf_pg_dsn_ref)
    telemetry = (
        BoundedTelemetrySink(
            max_items=512, max_bytes=8 * 1024 * 1024,
            batch_callback=lambda batch: pg_store.write_batch(batch),
            batch_size=32, flush_interval=0.5, max_retries=3, retain_delivered=False,
        )
        if pg_store is not None else BoundedTelemetrySink()
    )
    state_dir = Path(data_dir) if data_dir is not None else None
    if state_dir is not None:
        (state_dir / "tmp").mkdir(parents=True, exist_ok=True)
    if worker_generation == "auto":
        worker_generation = f"worker-{secrets.token_hex(8)}"
    pricing = PricingTable(pricing_db, aliases=pricing_aliases) if pricing_db is not None else None
    log_shutdown_s = _env_float("MPGATEWAY_LOG_SHUTDOWN_S", "UNICLAUDE_LOG_SHUTDOWN_S", default=3.0, low=0.1)
    if log_sink is None and bifrost_pg_dsn_ref is not None:
        log_sink = BifrostLogSink(
            postgres_connect_factory(
                broker, bifrost_pg_dsn_ref, statement_timeout_ms=3_000, lock_timeout_ms=1_000, keepalives=True
            ),
            max_items=_env_int("MPGATEWAY_LOG_QUEUE_ITEMS", "UNICLAUDE_LOG_QUEUE_ITEMS", default=128, low=1),
            max_bytes=_env_int("MPGATEWAY_LOG_QUEUE_BYTES", "UNICLAUDE_LOG_QUEUE_BYTES",
                               default=128 * 1048576, low=4096),
            batch_size=_env_int("MPGATEWAY_LOG_BATCH_SIZE", "UNICLAUDE_LOG_BATCH_SIZE", default=16, low=1),
            flush_interval=_env_float("MPGATEWAY_LOG_FLUSH_S", "UNICLAUDE_LOG_FLUSH_S", default=0.2, low=0.01),
            max_retries=_env_int("MPGATEWAY_LOG_RETRIES", "UNICLAUDE_LOG_RETRIES", default=3, low=0),
            pricing=pricing,
            skip_upstream_prefixes=skip_log_upstream_prefixes,
        )
    if plugins is None and decision_client is None:
        aistudio_ref = _decision_ref("OFFLOAD_DECISION_AISTUDIO_KEY", "OFFLOAD_DECISION_AISTUDIO_KEY_FILE", state_dir,
                                     "aistudio-decision.key")
        bifrost_ref = _decision_ref("OFFLOAD_DECISION_BIFROST_VK", "OFFLOAD_DECISION_VK_FILE", state_dir,
                                    "decision-api.vk")
        has_decision_key = False
        for ref in (aistudio_ref, bifrost_ref):
            if ref is None:
                continue
            try:
                if broker.resolve(ref) is not None:
                    has_decision_key = True
                    break
            except PermissionError:
                raise
            except (OSError, ValueError):
                continue
        if paths["decision_policy_path"] is not None or has_decision_key:
            from mpgateway_offload.decision_client import DecisionTierClient  # noqa: PLC0415 - optional plugin

            url_overrides = {
                tier: url for tier, url in (
                    ("aistudio", _env_str("OFFLOAD_DECISION_AISTUDIO_URL")),
                    ("bifrost", _env_str("OFFLOAD_DECISION_BIFROST_URL")),
                ) if url
            }
            decision_client = DecisionTierClient(
                broker=broker, egress=EgressPolicy(allow_private=True),
                aistudio_key=aistudio_ref,
                bifrost_vk=bifrost_ref,
                url_overrides=url_overrides or None,
                log_sink=(log_sink.submit if log_sink is not None and callable(getattr(log_sink, "submit", None)) else None),
            )
    automode_route = _env_str("MPGATEWAY_AUTOMODE_ROUTE", "AUTO_MODE_MODEL", "AUTO_MODE_LLM_MODEL",
                              default="automode-classifier")
    automode_timeout_s = _env_float("MPGATEWAY_AUTO_MODE_LLM_TIMEOUT", "MPGATEWAY_AUTOMODE_TIMEOUT_S",
                                    "AUTO_MODE_LLM_TIMEOUT", default=90.0, low=1.0)
    yolonot_timeout_s = _env_float("MPGATEWAY_YOLONOT_LLM_TIMEOUT_S", "YOLONOT_LLM_TIMEOUT", default=30.0, low=1.0)
    active_plugins = plugins if plugins is not None else load_plugin_bundle(
        enable_offload=enable_offload, enable_harness=enable_harness,
        subagent_policy_path=paths["subagent_policy_path"], decision_policy_path=paths["decision_policy_path"],
        offload_route=offload_route, tool_name_map=tool_name_map, data_dir=state_dir,
        claude_features_path=paths["claude_features_path"], codex_features_path=paths["codex_features_path"],
        agy_features_path=paths["agy_features_path"], route_names=lambda: config_loader.table().route_order,
        decision_client=decision_client, automode_route=automode_route,
        automode_timeout_s=automode_timeout_s, yolonot_timeout_s=yolonot_timeout_s,
    )
    health = HealthStore(state_dir / "route_health.json" if state_dir else None,
                         settings=CooldownSettings.from_env())
    safety_sentinel = SafetySentinelPlugin(paths["agy_safety_policy_path"], health)
    thought_signatures = ThoughtSignatureStore(state_dir / "thought_signatures.json" if state_dir is not None else None)
    thinking = ThinkingOrigin(state_dir / "thinking-origin.json" if state_dir else None)
    markers = FallbackMarkers(state_dir / "fallback-markers.json" if state_dir else None)
    ledger = CompactionLedger(state_dir / "compaction-ledger.json" if state_dir else None)
    compaction_doc = compaction_document(paths["compaction_policy_path"])
    overrides = overrides_document(paths["context_overrides_path"])
    record = record_document(paths["model_context_path"])
    bridge_doc = bridge_catalogs_document(paths["bridge_catalogs_path"])
    bridge_catalogs = BridgeCatalogs(
        bridge_doc, broker=broker, egress=egress, client_factory=catalog_client_factory,
        reserved_names=forbidden_names | frozenset(name for name in (upstream_key_env,) if name))
    client_gate_enabled = _env_bool("MPGATEWAY_CLIENT_GATE", "UNICLAUDE_CLIENT_GATE", default=True)
    client_gate = ClientBaseline(paths["client_baseline_path"], enabled=client_gate_enabled)
    barrier = AdmissionBarrier(max_inflight=max_inflight, worker_generation=worker_generation)
    executor = GatewayExecutor(registry=build_default_provider_registry(), thought_signatures=thought_signatures)
    count = (_counter(transport, upstream_base_url, upstream_key_env, thinking, broker=broker)
             if upstream_base_url else None)
    sync_count = (_sync_counter(broker, upstream_base_url, upstream_key_env, thinking, egress)
                  if upstream_base_url else None)
    effective_route_settings = route_settings if route_settings is not None else RouteSettings.from_env()
    runner = RouteRunner(
        config_loader=config_loader, executor=executor, transport=transport, health=health, thinking=thinking,
        markers=markers, ledger=ledger, compaction=compaction_doc,
        overrides=overrides, client_gate=client_gate, plugins=active_plugins,
        settings=effective_route_settings, data_dir=state_dir, telemetry=telemetry, log_sink=log_sink,
        count_tokens=count, pricing=pricing,
    )

    def management_key() -> SecretValue | None:
        return broker.resolve(_env_ref(cpa_management_key_env)) if cpa_management_key_env else None

    def upstream_key() -> SecretValue | None:
        return broker.resolve(_env_ref(upstream_key_env)) if upstream_key_env else None

    upstream = (UpstreamManagement(upstream_base_url, api_key=upstream_key, management_key=management_key, egress=egress)
                if upstream_base_url else None)

    offload_wiring: Any = None
    eff_classifier = (offload_classifier_route or "").strip() or None
    if eff_classifier:
        from .offload_wiring import OffloadWiring  # noqa: PLC0415 - optional offload plugin

        def _policy_getter() -> dict[str, Any] | None:
            return active_plugins.decision_config() if active_plugins is not None else None

        def _claude_features_getter() -> dict[str, Any] | None:
            return active_plugins.claude_record() if active_plugins is not None else None

        decision_usage_fn = getattr(log_sink, "record_decision_usage", None)
        offload_wiring = OffloadWiring(
            policy=_policy_getter, claude_features=_claude_features_getter, data_dir=state_dir,
            classifier_route=eff_classifier, offload_route=offload_route or "offload",
            ledger=ledger, compaction=runner.compaction_config, apply=offload_apply,
            prep_workers=offload_prep_workers, prep_queue=offload_prep_queue,
            hold_budget_s=offload_hold_budget_s, accept_client_features=offload_accept_features,
            accept_auxiliary_features=offload_accept_auxiliary_features,
            declaration=config_loader.table, budget_for=runner.budget_for, health=health,
            thinking=thinking, count_model=sync_count, decision_client=decision_client,
            record_decision_usage=decision_usage_fn if callable(decision_usage_fn) else None,
            log_sink=log_sink,
            fail_streak=_env_int("OFFLOAD_FAIL_STREAK", default=3, low=1),
            cool_off_s=_env_float("OFFLOAD_COOL_OFF_S", default=600.0, low=0.0),
            pricing=pricing,
            last_primary_served=runner.last_primary_served,
            probe_budget_tokens=_env_int("OFFLOAD_PROBE_BUDGET_TOKENS", default=0, low=0) or None,
            max_stage2_probe_bytes=_env_int("OFFLOAD_MAX_STAGE2_PROBE_BYTES", default=0, low=0) or None,
            require_stage1_for_stage2=_env_bool("OFFLOAD_REQUIRE_STAGE1_FOR_STAGE2", default=True),
        )

    perf_pool = PerfQueryPool(4)

    def extra_views() -> dict[str, Any]:
        views: dict[str, Any] = {"telemetry": telemetry.stats(), "perf_queue": telemetry.queue_view(),
                                 "perf_query_pool": perf_pool.status(),
                                 "agy_safety_sentinel": safety_sentinel.view()}
        if offload_wiring is not None:
            views["offload"] = offload_wiring.view()
            views["preparation_pool"] = offload_wiring.pool_view()
        stats = getattr(log_sink, "stats", None)
        if callable(stats):
            views["logs_queue"] = stats()
        return views

    admin_router = build_admin_router(
        runner=runner, config_loader=config_loader, health=health, upstream=upstream, plugins=active_plugins,
        record_document=record, data_dir=state_dir, extra_views=extra_views, models_dev_url=models_dev_url,
        egress=egress, bridge_catalogs=bridge_catalogs, catalog_client_factory=catalog_client_factory,
    )

    def persistence_probe() -> dict[str, int]:
        pending = [health.persistence_status()["pending"]] + [w.status()["pending"] for w in
                                                              (thinking.writer, markers.writer, ledger.writer)]
        pending.append(thought_signatures.persistence_status()["pending"])
        if active_plugins is not None:
            if active_plugins.session_store is not None:
                st = active_plugins.session_store.persistence_status()
                if isinstance(st, Mapping):
                    pending.append(bool(st.get("pending")))
            if active_plugins.harness is not None:
                translator = getattr(active_plugins.harness, "translator", None)
                cont = getattr(translator, "continuations", None) if translator is not None else None
                writer = getattr(cont, "_writer", None) or getattr(cont, "writer", None)
                if writer is not None and callable(getattr(writer, "status", None)):
                    pending.append(bool(writer.status().get("pending")))
        return {"outstanding": sum(1 for flag in pending if flag), "in_flight": 0}

    queues: dict[str, Any] = {"perf": telemetry.queue_view}
    if log_sink is not None and callable(getattr(log_sink, "stats", None)):
        queues["logs"] = log_sink.stats
    work_probes: dict[str, Any] = {"perf_query": perf_pool.status}
    if offload_wiring is not None:
        work_probes["preparation"] = offload_wiring.pool_view
    release_router = build_release_router(barrier, queues=queues, work=work_probes, persistence=persistence_probe)
    routers: list[APIRouter] = [admin_router, build_perf_router(pg_store, telemetry=telemetry, pool=perf_pool),
                                release_router]
    if active_plugins is not None:
        async def run_route(route: str, payload: dict[str, Any], headers: Any, dialect: str, *,
                            automode_protocol: str | None = None, automode_deadline: float | None = None,
                            internal_classifier: bool = False, offload_handoff: bool = False,
                            request_class: str | None = None, retrim: Any = None,
                            original_bytes: int | None = None) -> Any:
            path = {"anthropic": "/v1/messages", "openai": "/v1/chat/completions"}.get(dialect, "/v1/responses")
            raw_cls = (headers.get("x-claude-code-request-class") or "").strip().lower() or "none"
            eff_cls = request_class or ("offload_handoff" if offload_handoff else
                                        "internal_classifier" if internal_classifier else raw_cls)
            body_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            req_kwargs: dict[str, Any] = {
                "path": path, "payload": payload, "headers": headers, "body_bytes": body_bytes,
                "client_model": str(payload.get("model") or route), "routing_model": route,
                "stream": bool(payload.get("stream")), "request_class": eff_cls, "raw_request_class": raw_cls,
                "internal_classifier": internal_classifier, "automode_protocol": automode_protocol,
                "offload_retrim": retrim, "original_bytes": original_bytes,
            }
            if automode_deadline is not None and "automode_deadline" in _INBOUND_FIELDS:
                req_kwargs["automode_deadline"] = automode_deadline
            outcome = await runner.run(InboundRequest(**req_kwargs))
            response, _ = outcome_response(outcome, dialect, bool(payload.get("stream")))
            return response

        active_plugins.bind_route_runner(run_route)
        if state_dir is not None:
            log_max_bytes = _env_int("MPGATEWAY_YOLONOT_LOG_MAX_BYTES", "UNICLAUDE_YOLONOT_LOG_MAX_BYTES",
                                     "YOLONOT_LOG_MAX_BYTES", default=0, low=0) or None
            log_keep_lines = _env_int("MPGATEWAY_YOLONOT_LOG_KEEP_LINES", "UNICLAUDE_YOLONOT_LOG_KEEP_LINES",
                                      "YOLONOT_LOG_KEEP_LINES", default=0, low=0) or None
            routers.append(build_automode_router(
                active_plugins, run_route=run_route, data_dir=state_dir, callback_base_url=callback_base_url,
                yolonot_binary=yolonot_binary, trusted_host_patterns=tuple(trusted_host_patterns),
                trusted_path_patterns=tuple(trusted_path_patterns), yolonot_llm_timeout_s=yolonot_timeout_s,
                log_max_bytes=log_max_bytes, log_keep_lines=log_keep_lines))
    app = create_gateway_app(
        config_loader, runner=runner, barrier=barrier, telemetry=telemetry,
        admin_token=_resolve_admin_token(broker, admin_token_env, admin_token), plugins=active_plugins,
        routers=[*routers, *extra_routers], offload_wiring=offload_wiring,
    )
    app.add_middleware(AdmissionTrackingMiddleware, barrier=barrier)
    app.add_middleware(WorkerGenerationMiddleware, barrier=barrier)
    app.add_middleware(MallocTrimMiddleware, enabled=malloc_trim)
    writers = [health, thinking.writer, markers.writer, ledger.writer]
    hot_docs = [doc for doc in (compaction_doc, overrides, record, bridge_doc, safety_sentinel.document)
                if doc is not None]
    if active_plugins is not None and callable(getattr(active_plugins, "hot_documents", None)):
        hot_docs.extend(active_plugins.hot_documents())

    def _refresh_hot_docs() -> None:
        for label, loader in (
            ("routes", config_loader),
            *[(getattr(doc, "label", "hot_doc"), doc) for doc in hot_docs],
            ("client_baseline", client_gate),
        ):
            try:
                loader.refresh()
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("Hot document refresh failed for %s: %s", label, type(exc).__name__)

    jobs: list[Any] = [PeriodicJob("hot-docs-refresh", _refresh_hot_docs, interval_s=2.0)]
    if pg_store is not None:
        jobs.append(PerfMaintenance(pg_store))
    if pricing is not None:
        jobs.append(pricing.as_job())
    if state_dir is not None:
        jobs.append(DataDirSweeper(state_dir / "tmp", patterns=("*",), max_age_s=7 * 86400.0).as_job())

    @asynccontextmanager
    async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
        await to_thread.run_sync(_refresh_hot_docs)
        config_loader.set_background_mode(True)
        for doc in hot_docs:
            doc.set_background_mode(True)
        client_gate.set_background_mode(True)
        if pricing is not None:
            await to_thread.run_sync(pricing.refresh)
        for writer in writers:
            writer.start()
        await to_thread.run_sync(thought_signatures.start_background)
        safety_sentinel.start()
        for job in jobs:
            job.start()
        if active_plugins is not None:
            await active_plugins.start()
        if offload_wiring is not None:
            await offload_wiring.start()
        try:
            yield
        finally:
            config_loader.set_background_mode(False)
            for doc in hot_docs:
                doc.set_background_mode(False)
            client_gate.set_background_mode(False)
            if offload_wiring is not None:
                await offload_wiring.stop(3.0)
            if active_plugins is not None:
                await active_plugins.stop(3.0)
            for job in jobs:
                await to_thread.run_sync(job.stop, 3.0)
            perf_pool.close()
            if log_sink is not None and callable(getattr(log_sink, "close", None)):
                await to_thread.run_sync(log_sink.close, log_shutdown_s)
            if not await to_thread.run_sync(safety_sentinel.stop, 3.0):
                _LOGGER.warning("Safety sentinel did not stop during shutdown.")
            if not await to_thread.run_sync(thought_signatures.stop_background, 3.0):
                _LOGGER.warning("Thought signature state did not flush during shutdown.")
            for writer in writers:
                if not await to_thread.run_sync(writer.stop, 3.0):
                    _LOGGER.warning("A state writer did not flush during shutdown.")
            try:
                if not await to_thread.run_sync(telemetry.close, 5.0):
                    _LOGGER.warning("Telemetry sink did not fully drain during shutdown.")
            except Exception as exc:
                _LOGGER.warning("Telemetry sink close failed during shutdown: %s", type(exc).__name__)
            finally:
                if pg_store is not None and callable(getattr(pg_store, "close", None)):
                    await to_thread.run_sync(pg_store.close)
                await transport.aclose()

    app.router.lifespan_context = _lifespan
    app.state.transport = transport
    app.state.barrier = barrier
    app.state.telemetry = telemetry
    app.state.executor = executor
    app.state.runner = runner
    app.state.health = health
    app.state.config_loader = config_loader
    app.state.perf_pg_store = pg_store
    app.state.plugins = active_plugins
    app.state.agy_safety_sentinel = safety_sentinel.sentinel
    app.state.log_sink = log_sink
    app.state.offload_wiring = offload_wiring
    return app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mpgateway",
                                     description="Run the macOS Platform LLM routing gateway ASGI server.")
    env = os.environ.get
    parser.add_argument("--routes", required=True, type=Path, help="Route document (YAML or JSON).")
    parser.add_argument("--host", default=env("MPGATEWAY_HOST", "127.0.0.1"), help="Bind host (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=int(env("MPGATEWAY_PORT", "8081")), help="Bind TCP port.")
    parser.add_argument("--allow-private-upstreams", action="store_true", default=False,
                        help="Allow private/loopback upstream targets (e.g. a proxy on the container host).")
    parser.add_argument("--allowed-upstream-host", action="append", default=None, dest="allowed_upstream_hosts",
                        metavar="HOST", help="Allowlisted upstream hostname (repeatable).")
    parser.add_argument("--upstream-base-url", default=env("MPGATEWAY_UPSTREAM_BASE_URL") or env("CPA_API_BASE"),
                        help="Base URL serving every route-document candidate (e.g. http://proxy:8317/v1).")
    parser.add_argument("--upstream-key-env", default=env("MPGATEWAY_UPSTREAM_KEY_ENV"),
                        help="Environment variable name holding the upstream bearer key.")
    parser.add_argument("--cpa-management-key-env", default=env("MPGATEWAY_CPA_MANAGEMENT_KEY_ENV"),
                        help="Environment variable name holding the upstream management key (catalog, cooldowns).")
    parser.add_argument("--data-dir", type=Path, default=env("MPGATEWAY_DATA_DIR") or None,
                        help="Directory for persisted health, provenance and ledger state.")
    parser.add_argument("--settings-dir", type=Path, default=env("MPGATEWAY_SETTINGS_DIR") or None,
                        help="Directory holding the policy and feature files under their standard names.")
    parser.add_argument("--worker-generation", default=env("MPGATEWAY_WORKER_GENERATION") or None,
                        help="Worker generation token attested to the frontdoor.")
    parser.add_argument("--max-inflight", type=int, default=256, help="Maximum concurrent in-flight requests.")
    parser.add_argument("--connect-timeout", type=float, default=30.0, help="Upstream connect timeout (seconds).")
    parser.add_argument(
        "--read-timeout", type=float,
        default=float(env("MPGATEWAY_READ_IDLE_TIMEOUT") or env("UNICLAUDE_ROUTE_READ_IDLE_TIMEOUT") or "660"),
        help="Upstream read idle timeout in seconds (no total request deadline).",
    )
    parser.add_argument("--perf-pg-dsn-ref", default=env("MPGATEWAY_PERF_PG_DSN_REF") or None,
                        help="DSN reference (env:<VAR> or file:<0600-PATH>) for PostgreSQL telemetry.")
    parser.add_argument("--bifrost-pg-dsn-ref", default=env("MPGATEWAY_BIFROST_PG_DSN_REF") or None,
                        help="DSN reference for Bifrost log rows.")
    parser.add_argument("--pricing-db", type=Path, default=env("MPGATEWAY_PRICING_DB") or None,
                        help="Read-only Bifrost config.db used for notional cost.")
    parser.add_argument("--pricing-aliases", type=Path, default=env("MPGATEWAY_PRICING_ALIASES") or None,
                        help="JSON object mapping bare model names to price-table model names.")
    parser.add_argument("--skip-log-upstream-prefix", action="append", default=None,
                        help="Upstream id prefix whose requests are not written as gateway log rows (repeatable).")
    parser.add_argument("--yolonot-binary", default=env("MPGATEWAY_YOLONOT_BINARY", DEFAULT_YOLONOT_BINARY),
                        help="yolonot classifier executable for /api/auto-mode-bridge.")
    parser.add_argument("--trusted-remote", type=Path, default=env("MPGATEWAY_TRUSTED_REMOTE") or None,
                        help="JSON file {host_patterns: [...], path_patterns: [...]} merged with the repeatable flags.")
    parser.add_argument("--trusted-host-pattern", action="append", default=None,
                        help="Regex of remote hosts whose shell commands are relaxed from ask to allow (repeatable).")
    parser.add_argument("--trusted-path-pattern", action="append", default=None,
                        help="Regex of remote paths relaxed from ask to allow (repeatable).")
    parser.add_argument("--models-dev-url", default=env("MPGATEWAY_MODELS_DEV_URL", "https://models.dev/api.json"),
                        help="Capability catalog for openai-compatible models (cached under the data dir).")
    parser.add_argument("--enable-offload", action="store_true", default=False, help="Enable offload plugins.")
    parser.add_argument("--enable-harness", action="store_true", default=False, help="Enable harness plugins.")
    parser.add_argument("--offload-route", default=env("OFFLOAD_ROUTE") or None,
                        help="Target route for offload handoffs (default env OFFLOAD_ROUTE).")
    parser.add_argument("--offload-classifier-route", default=env("OFFLOAD_CLASSIFIER_ROUTE") or None,
                        help="Route for Stage-2 offload classification (default env OFFLOAD_CLASSIFIER_ROUTE).")
    parser.add_argument("--offload-apply", default=env("OFFLOAD_APPLY", "0"),
                        help="Apply offload handoffs when truthy; 0/false runs observation-only.")
    parser.add_argument("--offload-hold-budget", type=float, default=float(env("OFFLOAD_HOLD_BUDGET_S", "30")),
                        help="Maximum seconds to hold a request for offload classification/prep.")
    parser.add_argument("--offload-prep-workers", type=int, default=int(env("OFFLOAD_PREP_WORKERS", "4")),
                        help="Bounded offload preparation worker threads.")
    parser.add_argument("--offload-prep-queue", type=int, default=int(env("OFFLOAD_PREP_QUEUE", "8")),
                        help="Maximum queued offload preparation tasks.")
    parser.add_argument("--offload-accept-features", default=env("OFFLOAD_ACCEPT_FEATURES", "0"),
                        help="Accept client-feature offload fast paths when truthy.")
    parser.add_argument("--offload-accept-auxiliary-features", default=env("OFFLOAD_ACCEPT_AUXILIARY_FEATURES", "1"),
                        help="Accept auxiliary client-feature offload fast paths when truthy.")
    for key, filename in SETTINGS_FILES.items():
        parser.add_argument("--" + key.removesuffix("_path").replace("_", "-"), type=Path, default=None, dest=key,
                            help=f"Path to {filename} (overrides --settings-dir).")
    parser.add_argument("--log-level", default="info", choices=("critical", "error", "warning", "info", "debug"),
                        help="Uvicorn log verbosity.")
    return parser


def _read_optional_json(path: Path | None, label: str) -> Any:
    """Read an optional operator JSON file; a missing file (or a directory left by a dangling mount) is absent."""
    if path is None:
        return None
    if not path.is_file():
        _LOGGER.warning("%s not found at %s; continuing without it.", label, path)
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _read_aliases(path: Path | None) -> dict[str, str] | None:
    data = _read_optional_json(path, "Pricing aliases")
    if data is None:
        return None
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError("Pricing aliases must be a JSON object of strings.")
    return data


def _read_trusted_remote(path: Path | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    data = _read_optional_json(path, "Trusted remote patterns")
    if data is None:
        return (), ()
    hosts, paths = data.get("host_patterns", []), data.get("path_patterns", [])
    if not all(isinstance(x, str) for x in [*hosts, *paths]):
        raise ValueError("Trusted remote patterns must be lists of regular expression strings.")
    return tuple(hosts), tuple(paths)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse CLI arguments, construct the gateway runtime, and serve it with Uvicorn."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--wrapper-manifest" in raw_argv:
        from .manifest import wrapper_manifest

        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2))
        return 0
    args = _build_parser().parse_args(raw_argv)
    file_hosts, file_paths = _read_trusted_remote(args.trusted_remote)
    app = build_runtime_app(
        args.routes, allow_private_upstreams=args.allow_private_upstreams,
        allowed_upstream_hosts=_parse_allowed_upstream_hosts(args.allowed_upstream_hosts,
                                                             os.environ.get("MPGATEWAY_ALLOWED_UPSTREAM_HOSTS")),
        worker_generation=args.worker_generation, max_inflight=args.max_inflight,
        connect_timeout_s=args.connect_timeout, read_timeout_s=args.read_timeout,
        perf_pg_dsn_ref=_parse_dsn_ref(args.perf_pg_dsn_ref) if args.perf_pg_dsn_ref else None,
        enable_offload=args.enable_offload, enable_harness=args.enable_harness, offload_route=args.offload_route,
        offload_classifier_route=args.offload_classifier_route,
        offload_apply=str(args.offload_apply).strip().lower() not in ("", "0", "false", "no", "off"),
        offload_hold_budget_s=args.offload_hold_budget,
        offload_prep_workers=args.offload_prep_workers,
        offload_prep_queue=args.offload_prep_queue,
        offload_accept_features=str(args.offload_accept_features).strip().lower() not in ("", "0", "false", "no", "off"),
        offload_accept_auxiliary_features=(
            str(args.offload_accept_auxiliary_features).strip().lower() not in ("", "0", "false", "no", "off")
        ),
        upstream_base_url=args.upstream_base_url, upstream_key_env=args.upstream_key_env,
        cpa_management_key_env=args.cpa_management_key_env, data_dir=args.data_dir, settings_dir=args.settings_dir,
        models_dev_url=args.models_dev_url, **{key: getattr(args, key) for key in SETTINGS_FILES},
        bifrost_pg_dsn_ref=_parse_dsn_ref(args.bifrost_pg_dsn_ref) if args.bifrost_pg_dsn_ref else None,
        pricing_db=args.pricing_db, pricing_aliases=_read_aliases(args.pricing_aliases),
        skip_log_upstream_prefixes=tuple(args.skip_log_upstream_prefix or ()),
        callback_base_url=f"http://127.0.0.1:{args.port}", yolonot_binary=args.yolonot_binary,
        trusted_host_patterns=file_hosts + tuple(args.trusted_host_pattern or ()),
        trusted_path_patterns=file_paths + tuple(args.trusted_path_pattern or ()),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level, lifespan="on")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
