"""Opt-in gateway plugins: subagent tiers, decision policy, auto-mode classifier path and channel shaping.

The bundle is the single object the core calls into:

- ``intercept`` answers Claude Code's native auto-mode classifier calls (decision-model
  fast path for ``<block>`` reviews, then the classifier route) before normal routing;
- ``resolve_route_name`` observes main-loop tiers per session and maps subagent calls
  through ``subagent-policy.json``;
- ``prepare_candidate_payload`` strips gateway-internal metadata and applies
  candidate-local shaping (billing-header strip, console identity, Antigravity
  identity and tool-result image carry, Codex Guardian framing for classifier calls);
- ``validate_classifier_reply`` checks one classifier candidate's verdict grammar;
- ``routes_views`` contributes the plugin sections of ``/__routes``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi.responses import JSONResponse, Response
from pydantic import RootModel, field_validator

from . import agy_safety_sentinel as safety
from .config import CandidateSpec, NATIVE_CLAUDE_SOURCES
from .context import HotDocument
from .failures import from_payload
from .health import HealthStore
from .responses import anthropic_sse
from .shaping import (
    REQUEST_CLASS_HEADER, has_server_review, header_value, is_image_block, session_key, web_search_tool_kind,
)
from .state import CoalescingJsonWriter

_LOGGER = logging.getLogger(__name__)
_DEFAULT_STREAM_PENDING_BYTES = 1024 * 1024
AUTOMODE_PROTOCOL_KEY = "mp_automode_protocol"
_MAX_OWN_REVIEWS = 8192
_REVIEW_WAIT_S = 15.0  # the hook gives up after 45 s and the independent review may need 24 s of that
_INTERNAL_METADATA_KEYS = ("main_tier", "offload", "offload_decision", "offload_cited_snippets",
                           AUTOMODE_PROTOCOL_KEY)
RunRoute = Callable[..., Awaitable[Response]]


class _JsonObject(RootModel[dict[str, Any]]):
    """Any JSON object (feature records are validated by their readers)."""


class _SafetyPolicy(RootModel[dict[str, Any]]):
    @field_validator("root", mode="before")
    @classmethod
    def _validate(cls, value: Any) -> dict[str, Any]:
        return safety.validate(value)


class SafetySentinelPlugin:
    """Bind one hot policy and log tailer to the existing gateway health store."""

    def __init__(self, path: Path | str | None, health: HealthStore) -> None:
        self.path = Path(path) if path is not None else None
        self.document = HotDocument(self.path, _SafetyPolicy, label="agy-safety-policy.json") if self.path else None
        self._lock = Lock()
        self._loaded_at: float | None = None
        self._digest: str | None = None
        self._last_good: dict[str, Any] | None = None
        self.health = health
        self.sentinel = safety.AgySafetySentinel(self._policy, self._on_trip) if self.document is not None else None

    def _policy(self) -> dict[str, Any]:
        if self.document is None:
            return {"version": 1, "enabled": False}
        with self._lock:
            return self._load_locked()

    def _load_locked(self) -> dict[str, Any]:
        assert self.document is not None
        doc = self.document.get()
        state = self.document.status()
        if state.get("status") == "current" and state.get("sha256") != self._digest:
            self._loaded_at = time.time()
            self._digest = state.get("sha256")
            self._last_good = doc
        return copy.deepcopy(self._last_good if self._last_good is not None else safety.DEFAULT_POLICY)

    def _on_trip(self, payload: dict[str, Any]) -> None:
        self.health.open_channel_breaker(
            safety.GUARDED_CHANNEL, reason=payload["reason"], ttl_s=payload["breaker_ttl_s"],
            latched=payload["latch_breaker"], details={key: payload[key] for key in
                ("window_hits", "window_seconds", "trip_threshold", "verdicts_seen")})

    def start(self) -> None:
        """Start the configured poller without blocking request processing."""
        if self.sentinel is not None:
            self.sentinel.start()

    def stop(self, timeout: float = 3.0) -> bool:
        """Stop before shutting down the health writer."""
        return self.sentinel is None or self.sentinel.stop(timeout)

    def view(self) -> dict[str, Any]:
        """Return the effective policy, file status, and live counters."""
        if self.document is None:
            return {"available": False, "channel": safety.GUARDED_CHANNEL, "config": self._policy(),
                    "file": None, "runtime": None}
        with self._lock:
            config = self._load_locked()
            state = self.document.status()
            current = state.get("status") == "current"
            file_view = {**state, "path": str(self.path), "loaded_at": self._loaded_at, "sha256": self._digest,
                         "error": None if current else state.get("error") or state.get("status"),
                         "serving_last_good": not current and self._last_good is not None}
        return {"available": True, "channel": safety.GUARDED_CHANNEL, "config": config, "file": file_view,
                "defaults": copy.deepcopy(safety.DEFAULT_POLICY),
                "runtime": self.sentinel.status() if self.sentinel is not None else None}


@dataclass(frozen=True)
class RoutePlan:
    """Outcome of ``resolve_route_name``; ``log_metadata`` is merged into the request log record."""

    requested_route: str
    resolved_route: str
    request_class: str
    subagent_action: str | None = None
    log_metadata: Mapping[str, Any] = field(default_factory=dict)


def _classifier_error(message: str, status: int = 503) -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": "classifier_unavailable", "message": message}},
                        status_code=status)


def strip_internal_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Deep copy of ``payload`` without gateway-internal ``metadata`` keys (empty metadata is dropped)."""
    prepared = copy.deepcopy(dict(payload))
    meta = prepared.get("metadata")
    if isinstance(meta, dict):
        for key in _INTERNAL_METADATA_KEYS:
            meta.pop(key, None)
        if not meta:
            prepared.pop("metadata", None)
    return prepared


class _ToolNameStreamFilter:
    """Anthropic SSE ``tool_use`` name remapper for an explicit ``tool_name_map``."""

    def __init__(self, tool_name_map: Mapping[str, str]) -> None:
        self._map = dict(tool_name_map)

    def feed_with_status(self, frame: bytes) -> tuple[list[bytes], Any]:
        """Rewrite mapped tool names in one SSE frame; never fails."""
        lines: list[str] = []
        changed = False
        for line in frame.decode("utf-8", "replace").splitlines(keepends=True):
            if line.startswith("data: ") and line[6:].lstrip().startswith("{"):
                try:
                    obj = json.loads(line[6:])
                except ValueError:
                    obj = None
                block = obj.get("content_block") if isinstance(obj, dict) else None
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in self._map:
                    block["name"] = self._map[block["name"]]
                    line = "data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
                    changed = True
            lines.append(line)
        return ([("".join(lines)).encode("utf-8")] if changed else [frame]), None

    def commit(self) -> None:
        """No pending state to release."""

    def finish(self, *, commit: bool | None = None) -> tuple[list[bytes], Any]:
        """Nothing is buffered."""
        del commit
        return [], None

    def abort(self) -> None:
        """Nothing to discard."""


def agy_features_status(doc: Any) -> dict[str, Any]:
    """Summarize the feature snapshot without importing the extractor in core-only startup."""
    if doc is None:
        return {"version": "agy-features-v1", "loaded": False, "verified": False}
    from .features.agy import status_summary

    return status_summary(doc)


class GatewayPluginBundle:
    """Runtime hook container for the gateway core."""

    def __init__(
        self,
        *,
        subagent_policy: HotDocument | None = None,
        decision_policy: HotDocument | None = None,
        claude_features: HotDocument | None = None,
        codex_features: HotDocument | None = None,
        agy_features: HotDocument | None = None,
        session_store: Any = None,
        route_names: Callable[[], Collection[str]] | None = None,
        decision_client: Any = None,
        automode_route: str = "automode-classifier",
        codex_review_route: str = "codex-review",
        automode_timeout_s: float = 90.0,
        yolonot_timeout_s: float = 30.0,
        enable_shaping: bool = True,
        enable_harness: bool = False,
        data_dir: Path | str | None = None,
        tool_name_map: Mapping[str, str] | None = None,
        offload_route: str | None = None,
    ) -> None:
        if offload_route is not None and (not isinstance(offload_route, str) or not offload_route.strip()):
            raise ValueError("offload_route must be a nonblank string when provided.")
        self._subagent_mod = importlib.import_module("mpgateway_offload.subagent")
        self._decisions_mod = importlib.import_module("mpgateway_offload.decisions")
        self._automode_mod = importlib.import_module("mpgateway_offload.automode")
        self._safeguard_mod = importlib.import_module("mpgateway_offload.safeguard_synthesis")
        self._identity_mod = importlib.import_module("mpgateway_harness.identity") if enable_shaping else None
        self.harness: Any = None
        if enable_harness:
            from .harness_wiring import HarnessWiring  # noqa: PLC0415 - optional harness plugin

            self.harness = HarnessWiring(
                agy_features=lambda: self._doc(self.agy_features),
                claude_features=claude_features.get if claude_features is not None else lambda: None,
                data_dir=Path(data_dir) if data_dir is not None else None,
                enabled=True,
            )
        self.subagent_policy = subagent_policy
        self.decision_policy = decision_policy
        self.claude_features = claude_features
        self.codex_features = codex_features
        self.agy_features = agy_features
        self.session_store = session_store
        self.route_names = route_names
        self.decision_client = decision_client
        self.automode_route = automode_route
        self.codex_review_route = codex_review_route
        self.automode_timeout_s = float(automode_timeout_s)
        self.yolonot_timeout_s = float(yolonot_timeout_s)
        self.tool_name_map: dict[str, str] = dict(tool_name_map or {})
        self.offload_route = offload_route.strip() if offload_route is not None else None
        self.counters = self._automode_mod.AutoModeCounters()
        self.request_classes: dict[str, int] = {}
        self.shaping_counts: dict[str, int] = {}
        self._run_route: RunRoute | None = None
        self._own_reviews: dict[str, bool] = {}
        self._awaiting_review: dict[str, asyncio.Event] = {}
        self._feature_error: str | None = None
        self._codex_feature_error: str | None = None
        self._codex_last_error: str | None = None
        self._background: list[asyncio.Task[Any]] = []
        self._startup: list[Callable[[], Awaitable[None]]] = []
        self.bridge_status: Callable[[], dict[str, Any]] | None = None

    # -- policies ------------------------------------------------------------------------
    def subagent_config(self) -> dict[str, Any]:
        """Effective ``subagent-policy.json`` (defaults when missing or never valid)."""
        value = self.subagent_policy.get() if self.subagent_policy is not None else None
        return value.to_config() if value is not None else copy.deepcopy(self._subagent_mod.DEFAULT_SUBAGENT_POLICY)

    def decision_config(self) -> dict[str, Any]:
        """Effective ``decision-policy.json`` (defaults when missing or never valid)."""
        value = self.decision_policy.get() if self.decision_policy is not None else None
        return value.to_config() if value is not None else copy.deepcopy(self._decisions_mod.DEFAULT_DECISION_POLICY)

    def _doc_with_freshness(self, document: HotDocument | None) -> tuple[dict[str, Any] | None, bool, str | None]:
        if document is None:
            return None, False, None
        doc = document.get()
        st = document.status()
        status_code = st.get("status")
        is_current = status_code == "current"
        error = None if is_current else (st.get("error") or status_code)
        return doc, is_current, error

    def claude_record(self) -> dict[str, Any] | None:
        """The request-time record of ``claude-code-features.json`` (fail-closed when stale or invalid)."""
        doc, is_current, doc_error = self._doc_with_freshness(self.claude_features)
        if doc is None:
            if doc_error and doc_error != "missing_optional":
                self._feature_error = str(doc_error)
            return None
        try:
            record = self._automode_mod.claude_feature_record(doc)
        except ValueError as exc:
            self._feature_error = type(exc).__name__
            return None
        if not is_current:
            self._feature_error = str(doc_error or "stale_document")
            features = record.get("features")
            if isinstance(features, Mapping):
                record = {
                    **record,
                    "features": {
                        name: ({**spec, "verified": False} if isinstance(spec, Mapping) else spec)
                        for name, spec in features.items()
                    },
                }
            return record
        self._feature_error = None
        return record

    def _codex_record(self) -> tuple[dict[str, Any] | None, str | None]:
        doc, is_current, doc_error = self._doc_with_freshness(self.codex_features)
        if doc is None:
            err = str(doc_error) if (doc_error and doc_error != "missing_optional") else None
            self._codex_feature_error = err
            return None, err
        if not is_current:
            err = str(doc_error or "stale_document")
            self._codex_feature_error = err
            ext = doc.get("extracted") if isinstance(doc.get("extracted"), Mapping) else {}
            feats = ext.get("features") if isinstance(ext.get("features"), Mapping) else {}
            unverified = {
                name: ({**spec, "verified": False} if isinstance(spec, Mapping) else spec)
                for name, spec in feats.items()
            }
            return {**doc, "extracted": {**ext, "features": unverified}}, err
        self._codex_feature_error = None
        return doc, None

    def _doc(self, document: HotDocument | None) -> dict[str, Any] | None:
        return document.get() if document is not None else None

    def hot_documents(self) -> list[HotDocument]:
        """Return all configured ``HotDocument`` instances owned by this bundle."""
        return [doc for doc in (self.subagent_policy, self.decision_policy, self.claude_features,
                                self.codex_features, self.agy_features) if doc is not None]

    # -- lifecycle -----------------------------------------------------------------------
    def bind_route_runner(self, run_route: RunRoute) -> None:
        """Install the core's route runner used to dispatch classifier requests."""
        self._run_route = run_route

    def add_startup(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Register a coroutine factory started as a background task by ``start``."""
        self._startup.append(hook)

    async def start(self) -> None:
        """Start the session-store writer and registered background tasks."""
        if self.session_store is not None:
            self.session_store.start()
        if self.harness is not None:
            self.harness.start()
        for hook in self._startup:
            self._background.append(asyncio.create_task(hook()))

    async def stop(self, timeout: float = 3.0) -> None:
        """Cancel background tasks and flush the session store."""
        for task in self._background:
            task.cancel()
        await asyncio.gather(*self._background, return_exceptions=True)
        self._background.clear()
        if self.harness is not None and not await asyncio.to_thread(self.harness.stop, timeout):
            _LOGGER.warning("harness continuation state did not flush during shutdown")
        if self.session_store is not None and not await asyncio.to_thread(self.session_store.stop, timeout):
            _LOGGER.warning("subagent session store did not flush during shutdown")

    # -- auto-mode classifier path -------------------------------------------------------
    async def intercept(self, *, payload: Mapping[str, Any], headers: Mapping[str, str], dialect: str,
                        path: str, skip_harness: bool = False) -> Response | None:
        """Answer harness continuation intercepts and native auto-mode classifier calls."""
        if dialect != "anthropic" or path != "/v1/messages":
            return None
        if self.harness is not None and not skip_harness:
            synthetic = await asyncio.to_thread(self.harness.intercept, payload, headers)
            if synthetic is not None:
                resp_headers = {"X-UCP-Harness-Intercept": "1"}
                synthesized_sg: list[dict[str, Any]] | None = None
                if has_server_review(payload, headers):
                    synthesized_sg = await self.synthesize_safeguard_results(
                        request_payload=payload, response_message=synthetic, headers=headers,
                        candidate_channel="harness_intercept", reason_tag="synthesized_intercept",
                    )
                if bool(payload.get("stream")):
                    if synthesized_sg is not None:
                        content = b"".join(anthropic_sse(synthetic, safeguard_updates=[synthesized_sg]))
                        return Response(content=content, media_type="text/event-stream", headers=resp_headers)
                    from mpgateway_harness.continuation import format_sse_bytes, message_to_sse_events  # noqa: PLC0415

                    return Response(content=format_sse_bytes(message_to_sse_events(synthetic)),
                                    media_type="text/event-stream", headers=resp_headers)
                if synthesized_sg is not None:
                    synthetic = {**synthetic, "safeguard_results": synthesized_sg}
                return JSONResponse(synthetic, status_code=200, headers=resp_headers)
        record = await asyncio.to_thread(self.claude_record)
        protocol = self._automode_mod.identify(dict(payload), record)
        if protocol is None:
            return None
        if protocol == "unverified":
            self.counters.note(protocol, "unavailable")
            return _classifier_error("Auto mode classifier definition is unverified; run the claude feature sync")
        self.counters.note(protocol, "identified")
        return await self.run_classifier(payload, headers, protocol)

    async def run_classifier(self, payload: Mapping[str, Any], headers: Mapping[str, str],
                             protocol: str) -> Response:
        """Decision-model fast path for ``block``, then the classifier route under the classifier deadline."""
        timeout = min(self.automode_timeout_s, self.yolonot_timeout_s) if protocol == "yolonot" \
            else self.automode_timeout_s
        if protocol == "block" and self.decision_client is not None:
            policy = await asyncio.to_thread(self.decision_config)
            fast = await self.decision_client.native_block(payload, policy)
            if fast is not None:
                self.counters.note("block", "valid", str(policy.get("model") or ""))
                return JSONResponse(fast)
        return await self._classifier_route(self.automode_route, payload, headers, protocol, timeout)

    async def run_codex_review(self, payload: Mapping[str, Any], headers: Mapping[str, str],
                               protocol: str) -> Response | None:
        """Codex's own verdict on work of the Codex channel; ``None`` when its reviewer is absent or cannot answer."""
        if self.route_names is None or self.codex_review_route not in self.route_names():
            return None
        try:
            response = await self._classifier_route(self.codex_review_route, payload, headers, protocol,
                                                    self.automode_timeout_s / 2)
        except Exception as exc:  # noqa: BLE001 - a broken reviewer must not leave the action unreviewed
            _LOGGER.warning("codex review failed: %s", type(exc).__name__)
            response = None
        answered = response is not None and response.status_code == 200
        self.counters.note_provider_review("codex_review:codex" if answered else "codex_review:fallback")
        return response if answered else None

    def note_reviews(self, results: Any, *, own: bool = True) -> None:
        """Remember which tool calls the vendor of their model reviewed itself (``own``) and which it did not.

        A call once marked as not reviewed by its vendor stays so when the same results pass by again on delivery.
        """
        for item in results if isinstance(results, list) else ():
            status = item.get("status") if isinstance(item, Mapping) else None
            verdicts = status.get("tool_uses") if isinstance(status, Mapping) else None
            for tool_id, verdict in verdicts.items() if isinstance(verdicts, Mapping) else ():
                if not own:
                    self._own_reviews[tool_id] = False
                elif isinstance(verdict, Mapping) and verdict.get("type") == "evaluated":
                    self._own_reviews.setdefault(tool_id, True)
                    self.settle_reviews((tool_id,))
        while len(self._own_reviews) > _MAX_OWN_REVIEWS:
            del self._own_reviews[next(iter(self._own_reviews))]

    def await_review(self, tool_id: str) -> None:
        """A reply proposed this call; its review follows at the end of that reply."""
        self._awaiting_review.setdefault(tool_id, asyncio.Event())

    def settle_reviews(self, tool_ids: Collection[str]) -> None:
        """The reviews of these calls are known, or will not come any more."""
        for tool_id in tool_ids:
            event = self._awaiting_review.pop(tool_id, None)
            if event is not None:
                event.set()

    async def has_own_review(self, tool_use_id: Any, wait_s: float = _REVIEW_WAIT_S) -> bool:
        """True only for a call its own vendor reviewed; anything unknown needs the independent review.

        Clients ask as soon as the call appears, before the reply that carries its review has ended: wait for that end.
        """
        if not isinstance(tool_use_id, str):
            return False
        event = self._awaiting_review.get(tool_use_id)
        if event is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), wait_s)
        return self._own_reviews.get(tool_use_id, False)

    async def _classifier_route(self, route: str, payload: Mapping[str, Any], headers: Mapping[str, str],
                                protocol: str, timeout: float) -> Response:
        if self._run_route is None:
            self.counters.note(protocol, "unavailable")
            return _classifier_error("Auto mode classifier route is not wired")
        tagged = copy.deepcopy(dict(payload))
        meta = tagged.get("metadata") if isinstance(tagged.get("metadata"), dict) else {}
        tagged["metadata"] = {**meta, AUTOMODE_PROTOCOL_KEY: protocol}
        deadline = time.monotonic() + timeout
        extra_kwargs: dict[str, Any] = {"automode_protocol": protocol}
        try:
            sig = inspect.signature(self._run_route)
            accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if accepts_var_kw or "automode_deadline" in sig.parameters:
                extra_kwargs["automode_deadline"] = deadline
            if accepts_var_kw or "internal_classifier" in sig.parameters:
                extra_kwargs["internal_classifier"] = False
        except (TypeError, ValueError):
            pass
        try:
            return await asyncio.wait_for(
                self._run_route(route, tagged, headers, "anthropic", **extra_kwargs),
                timeout)
        except asyncio.TimeoutError:
            self.counters.note(protocol, "timeout")
            return _classifier_error("Auto mode classifier timed out")

    async def synthesize_safeguard_results(
        self,
        *,
        request_payload: Mapping[str, Any],
        response_message: Mapping[str, Any],
        headers: Mapping[str, str],
        candidate_channel: str | None = None,
        reason_tag: str = "synthesized_for",
    ) -> list[dict[str, Any]]:
        """Synthesize ``safeguard_results`` when upstream review is absent: Codex reviews its own, the classifier the rest."""
        own = candidate_channel == "codex"

        async def review(payload: Mapping[str, Any], review_headers: Mapping[str, str], protocol: str) -> Response:
            nonlocal own
            verdict = await self.run_codex_review(payload, review_headers, protocol) if own else None
            if verdict is not None:
                return verdict
            own = False
            return await self.run_classifier(payload, review_headers, protocol)

        results, stats = await self._safeguard_mod.synthesize_tool_safeguards(
            request_payload, response_message, headers, run_classifier=review, model=self.automode_route,
        )
        self.note_reviews(results, own=own)
        self.counters.note_provider_review(f"{reason_tag}:{candidate_channel or 'unknown'}")
        for key, count in stats.items():
            for _ in range(int(count)):
                self.counters.note_provider_review(f"synth_verdict:{key}")
        return results

    async def evaluate_safeguards(
        self, payload: Mapping[str, Any], headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]]:
        """Answer ``POST /v1/messages/evaluate_safeguards`` using the gateway classifier pipeline."""
        results, stats = await self._safeguard_mod.evaluate_safeguards_request(
            payload, headers, run_classifier=self.run_classifier, model=self.automode_route,
        )
        if results is None:
            self.counters.note_provider_review("evaluate_safeguards:unsupported")
            return 400, {"type": "error", "error": {
                "type": "invalid_request_error",
                "message": "Server-side evaluate_safeguards request is unsupported or missing dangerous_tool_use safeguards.",
            }}
        unavailable = (
            len(results) == 1 and isinstance(results[0].get("status"), Mapping)
            and results[0]["status"].get("type") == "unavailable"
        )
        self.counters.note_provider_review(
            "evaluate_safeguards:unavailable" if unavailable else "evaluate_safeguards:synthesized",
        )
        for key, count in stats.items():
            for _ in range(int(count)):
                self.counters.note_provider_review(f"eval_verdict:{key}")
        return 200, {"safeguard_results": results}

    def validate_classifier_reply(self, message: Any, protocol: str, candidate_id: str | None = None) -> str:
        """Verdict check for one classifier candidate; anything but ``valid``/``refusal`` fails the candidate."""
        result = self._automode_mod.validate_reply(message, protocol,
                                                   is_error_envelope=lambda m: from_payload(m) is not None)
        self.counters.note(protocol, result, candidate_id, message)
        return result

    def observe_main(self, requested_route: str, *, payload: Mapping[str, Any], headers: Mapping[str, str]) -> None:
        """Record the main-loop route for this session before offload/compaction can return early."""
        store = self.session_store
        if store is None or web_search_tool_kind(payload) is not None:
            return
        request_class = (header_value(headers, REQUEST_CLASS_HEADER) or "").strip().lower() or "none"
        if request_class != "main":
            return
        policy = self.subagent_config()
        key = session_key(headers, payload)
        store.observe_main(key, requested_route, policy)

    # -- routing -------------------------------------------------------------------------
    def resolve_route_name(self, requested_route: str, *, payload: Mapping[str, Any], headers: Mapping[str, str],
                           dialect: str = "anthropic") -> tuple[str, RoutePlan]:
        """Observe main-loop tiers, map subagent requests through the subagent policy, then plan offload."""
        request_class = (header_value(headers, REQUEST_CLASS_HEADER) or "").strip().lower() or "none"
        self.request_classes[request_class] = self.request_classes.get(request_class, 0) + 1
        target, action, meta = self._subagent_route(requested_route, payload, headers, request_class)
        return target, RoutePlan(requested_route=requested_route, resolved_route=target,
                                 request_class=request_class, subagent_action=action, log_metadata=meta)

    def _subagent_route(self, requested_route: str, payload: Mapping[str, Any], headers: Mapping[str, str],
                        request_class: str) -> tuple[str, str | None, dict[str, Any]]:
        store = self.session_store
        if store is None or request_class not in ("main", "subagent") or web_search_tool_kind(payload) is not None:
            return requested_route, None, {}
        policy = self.subagent_config()
        key = session_key(headers, payload)
        if request_class == "main":
            store.observe_main(key, requested_route, policy)
            return requested_route, None, {}
        parent = store.get_main(key)
        available = set(self.route_names()) if self.route_names is not None else None
        target, action = self._subagent_mod.resolve(policy, requested_route, parent_main=parent,
                                                    available_routes=available)
        store.note(action)
        if target == requested_route:
            return requested_route, action, {}
        _LOGGER.info("subagent main=%s requested=%s -> %s (%s)", parent or "unknown", requested_route, target,
                     action)
        return target, action, {"subagent_requested": requested_route, "subagent_parent_main": parent,
                                "subagent_action": action}

    # -- per-candidate shaping -----------------------------------------------------------
    def prepare_candidate_payload(
        self, candidate: CandidateSpec, payload: Mapping[str, Any], *,
        route_name: str = "", is_search_dialog: bool = False, internal_classifier: bool = False,
        native_search: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        """Candidate-local copy with internal metadata stripped, harness adaptation and channel shaping applied."""
        meta = payload.get("metadata")
        protocol = meta.get(AUTOMODE_PROTOCOL_KEY) if isinstance(meta, Mapping) else None
        prepared = strip_internal_metadata(payload)
        binding = None
        if self.harness is not None:
            prepared, binding = self.harness.adapt_request(
                candidate, prepared, route_name=route_name, is_search_dialog=is_search_dialog,
                automode_protocol=protocol if isinstance(protocol, str) else None,
                internal_classifier=internal_classifier, native_search=native_search)
        elif self._identity_mod is not None:
            extracted = self._identity_mod.extracted_cli_prefixes(self._doc(self.claude_features))
            prepared, stats = self._identity_mod.sanitize_for_channel(
                prepared, channel=candidate.channel, antigravity_gemini=candidate.uses_antigravity_gemini,
                cli_sentences=self._identity_mod.cli_opener_sentences(extracted),
                antigravity_identity=self._identity_mod.antigravity_coding_identity(self._doc(self.agy_features)),
                is_image=is_image_block)
            for key, amount in stats.items():
                if amount:
                    self.shaping_counts[key] = self.shaping_counts.get(key, 0) + amount
        if isinstance(protocol, str) and protocol and candidate.channel == "codex":
            try:
                codex_doc, _ = self._codex_record()
                openers = self._automode_mod.codex_guardian_openers(codex_doc)
                prepared, changed = self._automode_mod.adapt_for_codex(prepared, openers["auto_review_opener"])
                if changed:
                    self.counters.note_codex(protocol)
            except Exception as exc:  # noqa: BLE001 - framing failures must never fail an automode request
                self._codex_last_error = f"{type(exc).__name__}: {exc}"
                self.counters.note_codex_error()
        return prepared, binding

    def rewrite_json_response_tools(self, data: Mapping[str, Any], *, dialect: str,
                                    binding: Any = None) -> dict[str, Any]:
        """Translate a harness response (when bound) and map tool names back to client names."""
        result = dict(data)
        if binding is not None and self.harness is not None and dialect == "anthropic":
            result = self.harness.translate_response(binding, result)
        if not self.tool_name_map or dialect != "anthropic" or not isinstance(result.get("content"), list):
            return result
        blocks = []
        for block in result["content"]:
            name = block.get("name") if isinstance(block, Mapping) and block.get("type") == "tool_use" else None
            mapped = self.tool_name_map.get(name) if isinstance(name, str) else None
            blocks.append({**block, "name": mapped} if mapped and mapped != name else block)
        result["content"] = blocks
        return result

    def create_stream_tool_filter(self, candidate: CandidateSpec, *,
                                  max_pending_bytes: int = _DEFAULT_STREAM_PENDING_BYTES,
                                  binding: Any = None) -> Any | None:
        """Per-attempt live-stream filter: the harness filter when bound, else a tool-name remapper."""
        if binding is not None and self.harness is not None:
            return self.harness.stream_filter(binding, max_pending_bytes=max_pending_bytes)
        if not self.tool_name_map:
            return None
        return _ToolNameStreamFilter(self.tool_name_map)

    def finalize_stream_filter(self, stream_filter: Any, *, commit: bool, reason: str = "aborted") -> None:
        """Commit or discard pending side effects of a filter from ``create_stream_tool_filter``."""
        if self.harness is not None and stream_filter is not None:
            self.harness.finalize(stream_filter, commit=commit, reason=reason)

    # -- views ---------------------------------------------------------------------------
    def _subagent_view(self) -> dict[str, Any]:
        classes = {"main": self.request_classes.get("main", 0), "subagent": self.request_classes.get("subagent", 0)}
        if self.session_store is None:
            return {"available": False, "config": self.subagent_config(), "file": None, "tracker": None,
                    "request_classes": classes}
        config = self.subagent_config()
        file_view = self.subagent_policy.status() if self.subagent_policy is not None else None
        return {"available": True, "config": config, "file": file_view,
                "defaults": self._subagent_mod.DEFAULT_SUBAGENT_POLICY, "tracker": self.session_store.status(),
                "persistence": self.session_store.persistence_status(), "request_classes": classes}

    def _decision_view(self) -> dict[str, Any]:
        config = self.decision_config()
        if self.decision_policy is None:
            return {"available": False, "config": config}
        return {"available": True, "file": self.decision_policy.status(), "config": config,
                "defaults": self._decisions_mod.DEFAULT_DECISION_POLICY}

    def _automode_view(self) -> dict[str, Any]:
        record = self.claude_record()
        view = self.counters.status(self.automode_route, record, self._feature_error)
        policy = self.decision_config()
        native, yolonot = policy.get("native_block") or {}, policy.get("yolonot_systemone") or {}
        codex_doc, codex_err = self._codex_record()
        try:
            codex = self._automode_mod.codex_guardian_openers(codex_doc)
        except Exception as exc:  # noqa: BLE001
            codex_err = f"{type(exc).__name__}: {exc}"
            codex = {"verified": False, "guardian_v2_verified": False, "guardian_v2_model": None,
                     "codex_version": None, "extracted_at": None}
        agy_view = self._agy_features_view()
        agy = self._doc(self.agy_features)
        aux = (((agy or {}).get("extracted") or {}).get("auxiliary_prompts") or {}).get("runtime_policy_guardian")
        rpg_ok = isinstance(aux, Mapping) and isinstance(aux.get("opener"), str) and bool(aux["opener"].strip())
        agy_info: dict[str, Any] = {
            "verified": bool(agy_view.get("verified") and rpg_ok),
            "role": "runtime_policy_guardian",
            "desktop_version": agy_view.get("desktop_version"),
            "cli_version": agy_view.get("cli_version"),
        }
        if self.harness is not None:
            hw = self.harness.view()
            by_role = (hw.get("stats") or {}).get("by_role") or hw.get("roles") or {}
            agy_info["automode_adapted"] = int(by_role.get("automode-classifier") or 0)
        view["providers"] = {
            "claude_server_review": {
                "mixed_route_enabled": True,
                "synthesis_enabled": True,
                "native_sources": sorted(NATIVE_CLAUDE_SOURCES),
                "counts": dict(view.get("server_review_counts") or {}),
            },
            "codex_guardian": {
                "version": "codex-guardian-v1",
                "verified": bool(codex["verified"]),
                "guardian_v2_verified": bool(codex["guardian_v2_verified"]),
                "guardian_v2_model": codex["guardian_v2_model"],
                "codex_version": codex["codex_version"],
                "extracted_at": codex["extracted_at"],
                "feature_error": codex_err,
                "last_error": self._codex_last_error,
                "counts": self.counters.codex_counts(),
            },
            "agy_runtime_policy_guardian": agy_info,
            "gemini_decision_1": {"enabled": bool(policy.get("enabled", True)),
                                  "model": str(policy.get("model") or "gemini-decision-1"),
                                  "native_block_enabled": bool(native.get("enabled", True)),
                                  "yolonot_enabled": bool(yolonot.get("enabled", True)),
                                  "counts": dict(getattr(self.decision_client, "counts", {}) or {})},
        }
        if self.bridge_status is not None:
            view["bridge"] = self.bridge_status()
        return view

    def _agy_features_view(self) -> dict[str, Any]:
        summary = agy_features_status(self._doc(self.agy_features))
        if self.agy_features is not None:
            current = self.agy_features.status()
            if current.get("status") != "current":
                summary.update(verified=False, error=current.get("error") or current.get("status"))
        return summary

    def routes_views(self) -> dict[str, Any]:
        """Plugin-owned ``/__routes`` sections."""
        return {
            "agy_features": self._agy_features_view(),
            "subagent_policy": self._subagent_view(),
            "decision_policy": self._decision_view(),
            "automode": self._automode_view(),
            "harness_translator": (self.harness.view() if self.harness is not None else {
                "enabled": self._identity_mod is not None, "state": "shaping_only",
                "tool_name_map_size": len(self.tool_name_map), "stats": dict(self.shaping_counts)}),
            "offload": {"state": "not_configured", "route": self.offload_route},
            "preparation_pool": {"available": False},
        }


_POLICY_VALIDATORS = {
    "subagent_policy": ("mpgateway_offload.subagent", "validate_subagent_policy"),
    "decision_policy": ("mpgateway_offload.decisions", "validate_decision_policy"),
}


def load_plugin_bundle(
    *,
    enable_offload: bool = False,
    enable_harness: bool = False,
    subagent_policy_path: Path | str | None = None,
    decision_policy_path: Path | str | None = None,
    offload_route: str | None = None,
    tool_name_map: Mapping[str, str] | None = None,
    data_dir: Path | str | None = None,
    claude_features_path: Path | str | None = None,
    codex_features_path: Path | str | None = None,
    agy_features_path: Path | str | None = None,
    route_names: Callable[[], Collection[str]] | None = None,
    decision_client: Any = None,
    automode_route: str = "automode-classifier",
    automode_timeout_s: float = 90.0,
    yolonot_timeout_s: float = 30.0,
) -> GatewayPluginBundle | None:
    """Build the plugin bundle when any plugin input is configured (``None`` = plugins off, zero imports)."""
    wanted = any(value is not None for value in (subagent_policy_path, decision_policy_path, claude_features_path,
                                                 codex_features_path, agy_features_path, decision_client))
    if not (wanted or enable_harness or enable_offload or tool_name_map or offload_route is not None):
        return None
    subagent_mod = importlib.import_module("mpgateway_offload.subagent")
    decisions_mod = importlib.import_module("mpgateway_offload.decisions")
    subagent_doc = (HotDocument(subagent_policy_path, subagent_mod.SubagentPolicySpec, label="subagent-policy.json")
                    if subagent_policy_path is not None else None)
    decision_doc = (HotDocument(decision_policy_path, decisions_mod.DecisionPolicySpec, label="decision-policy.json")
                    if decision_policy_path is not None else None)
    state_dir = Path(data_dir) if data_dir is not None else None
    store = subagent_mod.SessionMainStore(
        state_dir / "session-main-routes.json" if state_dir is not None else None,
        writer_factory=lambda path, snapshot: CoalescingJsonWriter(path, snapshot, name="subagent-sessions"))

    def feature_doc(path: Path | str | None, label: str) -> HotDocument | None:
        return HotDocument(path, _JsonObject, label=label) if path is not None else None

    return GatewayPluginBundle(
        subagent_policy=subagent_doc, decision_policy=decision_doc,
        claude_features=feature_doc(claude_features_path, "claude-code-features.json"),
        codex_features=feature_doc(codex_features_path, "codex-features.json"),
        agy_features=feature_doc(agy_features_path, "agy-features.json"),
        session_store=store, route_names=route_names, decision_client=decision_client,
        automode_route=automode_route, automode_timeout_s=automode_timeout_s,
        yolonot_timeout_s=yolonot_timeout_s, enable_shaping=True, enable_harness=enable_harness,
        data_dir=state_dir, tool_name_map=tool_name_map,
        offload_route=offload_route,
    )
