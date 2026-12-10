"""One routing decision per response over an injected route executor.

Two layers, in order:
1. Source adaptation: when a request matches a verified client feature allowed on the fast path,
   handoff goes straight to the fast-path route without calling the classifier.
2. Conservative classification: deterministic guards keep typed user input and errored/rejected
   tool results on the original model; everything else builds a classifier probe and resolves the
   verdict. Candidate ordering, fallback chains, effort tables and cooldowns stay in the gateway.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from . import claude_code_requests as CC
from .offload_eval import Invalid, digest, has_converter_dropped_media, unsupported_blocks
from .offload_policy import (OFFLOAD_ROUTE, cites_elided, classifier_body, execution_body,
                             offload_guard, parse_decision, route_alias, typed_user_input)
from .offload_turn import locate_turn

VERSION = "offload-router-v1"
UNSET = object()


class Config:
    """Validated offload router configuration over one routes declaration."""

    def __init__(
        self,
        declaration: Mapping[str, Any] | None,
        *,
        classifier_route: str | None = None,
        offload_route: str | None = OFFLOAD_ROUTE,
        fast_path_route: str | None = None,
        features: Mapping[str, Any] | None = None,
        accept_client_features: bool = False,
        accept_auxiliary_features: bool = False,
        classifier_effort: str | None = None,
        budget_tokens: int | Callable[[], int | None] | None = None,
        fast_path_budget_tokens: int | Callable[[], int | None] | None = None,
        measure: Callable[[Any], int] | None = None,
        carries_tool_result_images: bool = False,
        human_guard: bool = True,
        classifier_measure: Callable[[Any], int] | None = None,
        measure_for_model: Callable[[str], Callable[[Any], int] | None] | None = None,
        probe_budget_tokens: int | Callable[[], int | None] | None = None,
        route_gate: Callable[[dict[str, Any], Mapping[str, str] | None], str | None] | None = None,
    ) -> None:
        targets = set((declaration or {}).get("routes") or {})
        self.offload_route = route_alias(offload_route) if offload_route else None
        self.fast_path_route = route_alias(fast_path_route) if fast_path_route else None
        self.classifier_route = route_alias(classifier_route) if classifier_route else None
        self.features = features
        self.accept_client_features = bool(accept_client_features)
        self.accept_auxiliary_features = bool(accept_auxiliary_features)
        self.classifier_effort = classifier_effort
        self._budget_tokens = budget_tokens
        self._fast_path_budget_tokens = fast_path_budget_tokens
        self._probe_budget_tokens = probe_budget_tokens
        self.route_gate = route_gate
        self.measure = measure
        self.classifier_measure = classifier_measure
        self.measure_for_model = measure_for_model
        self.carries_tool_result_images = bool(carries_tool_result_images)
        self.missing = sorted(
            name for name in (self.offload_route, self.fast_path_route, self.classifier_route)
            if name and name not in targets)
        self.enabled = not self.missing and bool(self.offload_route)
        spec = ((features or {}).get("features") or {}).get("injected_context") or {}
        pair = spec.get("requires") or []
        self.injected_wrappers: list[tuple[str, str]] = (
            [(str(pair[0]), str(pair[1]))] if len(pair) == 2 and spec.get("verified") else [])
        self.human_markers = tuple(CC.QUEUED_USER_MARKERS)
        self.rejection_markers = tuple(CC.REJECTION_MARKERS)
        self.human_guard = bool(human_guard)
        head = ((features or {}).get("features") or {}).get("instructions_header") or {}
        self.keep_prefixes: list[str] = (
            [self.injected_wrappers[0][0] + "\n" + head["text"]]
            if self.injected_wrappers and head.get("verified") else [])
        self.internal_routes = {r for r in (self.offload_route, self.classifier_route) if r}
        declared_premium = (declaration or {}).get("premium_routes") or []
        self.premium_routes = {n for n in declared_premium if isinstance(n, str)}

    @property
    def budget_tokens(self) -> int | None:
        """Current token budget for the offload route (evaluated live when callable)."""
        value = self._budget_tokens
        return value() if callable(value) else value

    @property
    def fast_path_budget_tokens(self) -> int | None:
        """Current token budget for the fast-path route (falls back to ``budget_tokens`` when unset)."""
        value = self._fast_path_budget_tokens
        if value is None:
            return self.budget_tokens
        return value() if callable(value) else value

    @property
    def probe_budget_tokens(self) -> int | None:
        """Independent classifier-probe token ceiling (keeps Stage-2 probes compact and fast)."""
        value = self._probe_budget_tokens
        return value() if callable(value) else value

    @property
    def client_blocks(self) -> tuple[tuple[str, str], ...]:
        """Wrapper and notification tag pairs that mark client-generated outer text."""
        return tuple(self.injected_wrappers) + tuple(CC.NOTIFICATION_BLOCKS)

    def describe(self) -> dict[str, Any]:
        """Content-free summary of active routes, flags and verified feature metadata."""
        return {"version": VERSION, "enabled": self.enabled, "offload_route": self.offload_route,
                "fast_path_route": self.fast_path_route or self.offload_route,
                "classifier_route": self.classifier_route, "missing_routes": list(self.missing),
                "accept_client_features": self.accept_client_features,
                "accept_auxiliary_features": self.accept_auxiliary_features,
                "features_verified_against": (self.features or {}).get("verified_against"),
                "features_stale": (self.features or {}).get("stale"),
                "injected_wrappers": len(self.injected_wrappers), "keep_prefixes": len(self.keep_prefixes),
                "premium_routes": sorted(self.premium_routes), "budget_tokens": self.budget_tokens,
                "probe_budget_tokens": self.probe_budget_tokens,
                "measures_tokens": callable(self.measure),
                "carries_tool_result_images": self.carries_tool_result_images}


def _keep(request: dict[str, Any], basis: str, **extra: Any) -> dict[str, Any]:
    return {"version": VERSION, "action": "keep", "basis": basis,
            "requested_model": request.get("model"), "target_route": None,
            "body": request, "body_unchanged": True, **extra}


def _assert_elision_only(request: dict[str, Any], body: dict[str, Any], elided: Sequence[int]) -> None:
    before = request.get("messages") or []
    after = body.get("messages") or []
    if len(before) != len(after):
        raise Invalid("handoff_changed_the_message_count")
    elided_set = set(elided)
    for index, (old, new) in enumerate(zip(before, after)):
        if (old or {}).get("role") != (new or {}).get("role"):
            raise Invalid("handoff_changed_a_role")
        if index in elided_set:
            continue
        if digest(old) != digest(new):
            raise Invalid("handoff_edited_a_message_it_did_not_elide")


def _handoff(request: dict[str, Any], config: Config, basis: str, budget_tokens: Any = UNSET,
             target_route: str | None = None, **extra: Any) -> dict[str, Any]:
    if not config.carries_tool_result_images and has_converter_dropped_media(request):
        raise Invalid("media_not_carried")
    route = target_route or config.offload_route
    if route is None:
        raise Invalid("missing_offload_route")
    if budget_tokens is UNSET:
        budget_tokens = config.budget_tokens
    body, changed, elided = execution_body(request, route=route, budget_tokens=budget_tokens,
                                           measure=config.measure, keep_prefixes=config.keep_prefixes)
    if set(changed) - {"model", "messages"}:
        raise Invalid("handoff_changed_more_than_the_route")
    if "messages" in changed and not elided:
        raise Invalid("handoff_changed_messages_without_eliding")
    _assert_elision_only(request, body, elided)
    if (digest({k: v for k, v in body.items() if k not in {"model", "messages"}})
            != digest({k: v for k, v in request.items() if k not in {"model", "messages"}})):
        raise Invalid("request_content_changed_by_router")
    return {"version": VERSION, "action": "offload", "basis": basis,
            "requested_model": request.get("model"), "target_route": route,
            "body": body, "body_unchanged": False, "handoff_elided": len(elided), **extra}


def retrim_handoff(request: dict[str, Any], config: Config, *, budget_tokens: int | None,
                   target_route: str | None = None, verdict: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    """Re-trim ``request`` from scratch for a candidate with a different context window."""
    decision = _handoff(request, config, "retrim", budget_tokens=budget_tokens, target_route=target_route)
    body = decision["body"]
    before = request.get("messages") or []
    after = body.get("messages") or []
    elided = [i for i, (old, new) in enumerate(zip(before, after)) if digest(old) != digest(new)]
    if verdict is not None and cites_elided(verdict, elided):
        raise Invalid("offload_elided_cited_message")
    return body, len(elided)


def calibrate_handoff(
    request: dict[str, Any],
    config: Config,
    *,
    sent_body: dict[str, Any],
    limit: int,
    reported_tokens: int | None = None,
    model: str | None = None,
    target_route: str | None = None,
    verdict: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], int, int] | None:
    """Delta-calibrate a rejected handoff using the upstream's exact ``(reported_tokens, limit)``.

    When a token counter omits uncounted overhead (such as thinking signatures), let
    ``delta = max(0, reported_tokens - count(sent_body))`` and re-trim to ``limit - delta``.
    Returns ``(new_body, elided_count, calibrated_budget)`` or ``None`` when calibration is
    impossible, cites an elided message, or does not fit.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return None
    if not isinstance(reported_tokens, int) or isinstance(reported_tokens, bool) or reported_tokens <= limit:
        return None
    measure = config.measure_for_model(model) if (model and callable(config.measure_for_model)) else None
    if not callable(measure):
        measure = config.measure
    if not callable(measure):
        return None
    delta = max(0, reported_tokens - measure(sent_body))
    calibrated_budget = limit - delta
    if calibrated_budget <= 0:
        return None
    cal_config = config
    if measure is not config.measure:
        cal_config = copy.copy(config)
        cal_config.measure = measure
    try:
        new_body, elided_count = retrim_handoff(request, cal_config, budget_tokens=calibrated_budget,
                                                target_route=target_route, verdict=verdict)
    except Invalid:
        return None
    if digest(new_body.get("messages")) == digest(sent_body.get("messages")):
        return None
    if measure(new_body) > calibrated_budget:
        return None
    return new_body, elided_count, calibrated_budget


def plan(request: Any, *, config: Config, headers: Mapping[str, str] | None = None,
         entry_proof: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Decide as far as possible without asking any model.

    Returns either ``{"final": decision}`` or ``{"probe": body, "source": ..., "elided": ..., ...}``.
    """
    if not isinstance(request, dict) or not request.get("model"):
        raise Invalid("invalid_router_request")
    if request["model"] in config.internal_routes or request["model"] == config.fast_path_route:
        return {"final": _keep(request, "explicit_route_not_reclassified")}
    if not config.enabled:
        return {"final": _keep(request, "router_disabled", missing_routes=list(config.missing))}
    is_premium = not config.premium_routes or request["model"] in config.premium_routes
    # Non-premium pools can carry client forks, but ordinary coding turns need no recognition.
    may_fast_path = (is_premium or entry_proof is not None or config.accept_client_features
                     or (config.accept_auxiliary_features and any(
                         key.lower() == CC.REQUEST_CLASS_HEADER and str(value).strip().lower() == "auxiliary"
                         for key, value in (headers or {}).items())))
    source: dict[str, Any] | None = None
    if config.features is not None and may_fast_path:
        try:
            source = CC.recognize(request, features=config.features, headers=headers)
        except Invalid:
            if not is_premium:
                return {"final": _keep(request, "route_not_premium")}
            raise
        try:
            fast, why = CC.fast_path_allowed(
                source, entry_proof=entry_proof,
                accept_verified=config.accept_client_features,
                accept_auxiliary=config.accept_auxiliary_features)
        except Invalid as exc:
            return {"final": _keep(request, "source_recognition_refused", source=source, error=str(exc))}
        if fast:
            try:
                fast_route = config.fast_path_route or config.offload_route
                fast_budget = config.fast_path_budget_tokens
                return {"final": _handoff(request, config, "feature_policy:" + why,
                                          budget_tokens=fast_budget, target_route=fast_route, source=source),
                        "budget_tokens": fast_budget}
            except Invalid as exc:
                return {"final": _keep(request, "handoff_unsafe:" + str(exc), source=source, error=str(exc))}
    elif entry_proof is not None:
        return {"final": _keep(request, "source_recognition_refused", source=None, error="no_verified_signatures")}
    if not is_premium:
        return {"final": _keep(request, "route_not_premium", source=source)}
    if callable(config.route_gate):
        gate_reason = config.route_gate(request, headers)
        if gate_reason:
            return {"final": _keep(request, "cost_gate:" + str(gate_reason), source=source)}
    try:
        turn = locate_turn(request, injected_wrappers=config.injected_wrappers)
    except Invalid:
        turn = None
    human = bool(typed_user_input(turn, config.human_markers, config.client_blocks)) if turn else None
    guard = offload_guard(turn, request, human_markers=config.human_markers,
                          rejection_markers=config.rejection_markers, client_blocks=config.client_blocks,
                          check_human=config.human_guard) if turn else None
    if guard:
        return {"final": _keep(request, "guard:" + guard, source=source, guard=guard, human_input=human)}
    if not config.classifier_route:
        return {"final": _keep(request, "no_classifier_configured", source=source, human_input=human)}
    meta: dict[str, Any] = {}
    budget = config.budget_tokens
    probe_budget = config.probe_budget_tokens
    try:
        probe = classifier_body(request, route=config.classifier_route, effort=config.classifier_effort,
                                injected_wrappers=config.injected_wrappers, budget_tokens=budget,
                                measure=config.measure, keep_prefixes=config.keep_prefixes,
                                probe_budget_tokens=probe_budget, out=meta)
    except Invalid as exc:
        extra: dict[str, Any] = {}
        if str(exc) == "unsupported_content_type":
            extra["unsupported_blocks"] = unsupported_blocks(request)
        return {"final": _keep(request, "classifier_input_unsupported", source=source, error=str(exc), **extra)}
    return {"probe": probe, "source": source, "elided": meta.get("elided") or [], "human_input": human,
            "budget_tokens": budget, "initial_tokens": meta.get("initial_tokens"),
            "images_hidden": meta.get("images_hidden") or 0,
            "documents_hidden": meta.get("documents_hidden") or 0,
            "attached": meta.get("attached") or 0}


def retrim_probe(request: dict[str, Any], config: Config, step: Mapping[str, Any], *,
                 limit: int, reported_tokens: int | None = None) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Re-trim the classifier probe against the classifier's own reported limit and counter."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return None
    c_measure = getattr(config, "classifier_measure", None)
    if not callable(c_measure) or not config.classifier_route:
        return None
    meta: dict[str, Any] = {}
    probe = classifier_body(request, route=config.classifier_route, effort=config.classifier_effort,
                            injected_wrappers=config.injected_wrappers,
                            budget_tokens=step.get("budget_tokens"), measure=config.measure,
                            envelope_budget=limit, envelope_measure=c_measure,
                            reported_tokens=reported_tokens, keep_prefixes=config.keep_prefixes, out=meta)
    if set(meta.get("elided") or ()) <= set(step.get("elided") or ()):
        return None
    return probe, meta


def retrim_probe_for_budget(
    request: dict[str, Any],
    config: Config,
    step: Mapping[str, Any],
    *,
    limit: int,
    model: str | None = None,
    base_probe: dict[str, Any] | None = None,
    base_meta: Mapping[str, Any] | None = None,
    reported_tokens: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Fit the classifier probe to one candidate's own context/pricing-tier budget ``limit``.

    Prefers ``config.measure_for_model(model)`` so each candidate family is measured with its own
    counter. Returns ``(base_probe, base_meta)`` unchanged on the fast path when it already fits;
    otherwise rebuilds and elides from ``request`` and returns ``None`` if even full middle elision
    exceeds ``limit``.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0 or not config.classifier_route:
        return None
    measure = config.measure_for_model(model) if (model and callable(config.measure_for_model)) else None
    if not callable(measure):
        measure = getattr(config, "classifier_measure", None)
    if not callable(measure):
        measure = config.measure
    if not callable(measure):
        measure = lambda obj: max(1, len(encoded(obj)) // 3)
    if base_probe is not None and reported_tokens is None:
        if measure(base_probe) <= limit:
            return base_probe, dict(base_meta or {})
    meta: dict[str, Any] = {}
    probe = classifier_body(
        request, route=config.classifier_route, effort=config.classifier_effort,
        injected_wrappers=config.injected_wrappers,
        budget_tokens=step.get("budget_tokens"), measure=config.measure,
        envelope_budget=limit, envelope_measure=measure,
        reported_tokens=reported_tokens, keep_prefixes=config.keep_prefixes, out=meta,
    )
    actual = meta.get("envelope_tokens")
    if not isinstance(actual, int):
        actual = measure(probe)
    if actual > limit:
        return None
    return probe, meta


def resolve(request: dict[str, Any], *, config: Config, source: Mapping[str, Any] | None, response: Any,
            elided: Sequence[int] = (), budget_tokens: Any = UNSET) -> dict[str, Any]:
    """Turn a classifier reply into the final decision; anything invalid or unsafe keeps."""
    verdict = parse_decision(response, request, injected_wrappers=config.injected_wrappers, elided=elided)
    if verdict["action"] != "offload":
        return _keep(request, "classifier:" + (verdict.get("gate") or verdict.get("error", "keep")),
                     source=source, classifier=verdict)
    try:
        return _handoff(request, config, "classifier:" + verdict["gate"],
                        budget_tokens=budget_tokens, source=source, classifier=verdict)
    except Invalid as exc:
        return _keep(request, "handoff_unsafe:" + str(exc), source=source, classifier=verdict, error=str(exc))


def classifier_failed(request: dict[str, Any], *, source: Mapping[str, Any] | None, error: str) -> dict[str, Any]:
    """Keep the original request when the classifier is unavailable, timed out or busy."""
    return _keep(request, "classifier_unavailable", source=source, error=error)


def decide(request: dict[str, Any], *, config: Config, execute: Callable[[dict[str, Any]], Any],
           headers: Mapping[str, str] | None = None, entry_proof: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Synchronous convenience path over an injected ``execute(probe) -> response`` callable."""
    step = plan(request, config=config, headers=headers, entry_proof=entry_proof)
    if "final" in step:
        return step["final"]
    try:
        response = execute(step["probe"])
    except Exception as exc:  # noqa: BLE001
        return classifier_failed(request, source=step["source"], error=type(exc).__name__)
    return resolve(request, config=config, source=step["source"], response=response,
                   elided=step.get("elided") or [], budget_tokens=step.get("budget_tokens", UNSET))


def assert_identity_preserved(response: Mapping[str, Any], decision: Mapping[str, Any]) -> dict[str, Any]:
    """Verify the reply still names the model the client asked for, never the internal offload route."""
    if response.get("model") != decision["requested_model"]:
        raise Invalid("response_impersonates_a_different_model")
    served = (response.get("_route") or {}).get("selected_model")
    return {"requested_model": decision["requested_model"], "served_internally": served,
            "action": decision["action"], "target_route": decision["target_route"]}
