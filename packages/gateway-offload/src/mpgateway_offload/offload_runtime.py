"""Async request driver for the offload pipeline over an injected ``run_route`` callable.

Streaming is routed by holding the prompt before the first upstream byte:
1. Run preparation (parse, feature recognition, deterministic guards, optional trim, probe build)
   on the bounded ``PreparationPool`` under the per-request ``hold_budget_s`` deadline.
2. Optionally run the Stage-1 decision gate (short-circuit ``keep`` or high-confidence direct
   ``offload``); otherwise send one non-streaming classifier probe through ``run_route`` with
   ``internal_classifier=True``, retrying once with ``retrim_probe`` if the classifier replies
   ``400`` + ``x-ucp-route-error: too_long`` with an exact limit.
3. On ``apply=True`` handoff, dispatch via ``run_route`` with ``offload_handoff=True`` and a
   per-candidate ``retrim`` callback. If the handoff returns ``too_long`` with the same budget and
   exact reported tokens, run one delta-calibrated retry; on any remaining non-200 status or
   ``x-ucp-route-error`` header, replay the original payload unchanged to the client's own route.
4. Keep/observe mode (``apply=False``) always sends the original payload unchanged (or returns
   ``None`` when ``passthrough_when_kept=True`` so the caller runs its normal route loop).
"""

from __future__ import annotations

import asyncio
import collections
import copy
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from starlette.requests import ClientDisconnect

from . import offload_decision_gate as _DG
from . import offload_router as R
from . import prep_pool as pool_mod
from .offload_eval import Invalid, encoded, loads

VERSION = "offload-runtime-v3"
ROUTE_ERROR_HEADER = "x-ucp-route-error"
TOO_LONG_TOKENS_HEADER = "x-ucp-too-long-tokens"
TOO_LONG_LIMIT_HEADER = "x-ucp-too-long-limit"
TOO_LONG_MODEL_HEADER = "x-ucp-too-long-model"

RunRoute = Callable[..., Awaitable[Any]]


def _header(headers: Mapping[str, Any] | None, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value) if value is not None else None
    return None


def _route_error(response: Any) -> str | None:
    return _header(getattr(response, "headers", None), ROUTE_ERROR_HEADER)


def _too_long_numbers(response: Any) -> tuple[int | None, int | None]:
    headers = getattr(response, "headers", None)

    def positive(name: str) -> int | None:
        raw = _header(headers, name)
        try:
            value = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    return positive(TOO_LONG_LIMIT_HEADER), positive(TOO_LONG_TOKENS_HEADER)


def _too_long_model(response: Any) -> str | None:
    value = _header(getattr(response, "headers", None), TOO_LONG_MODEL_HEADER)
    return value.strip() if isinstance(value, str) and value.strip() else None


def tool_provenance(request: Mapping[str, Any], answer: bytes | Mapping[str, Any]) -> list[dict[str, Any]]:
    """For each ``tool_use`` in ``answer``, report whether its longest string argument appears verbatim in ``request``."""
    try:
        haystack = encoded(request).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return []
    try:
        parsed = json.loads(answer.decode("utf-8")) if isinstance(answer, bytes) else answer
        content = (parsed or {}).get("content") or []
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        strings = [v for v in (block.get("input") or {}).values() if isinstance(v, str)]
        longest = max(strings, key=len) if strings else ""
        out.append({"name": block.get("name"), "arg_chars": len(longest),
                    "arg_in_history": bool(longest) and longest in haystack})
    return out


def _journal_row(decision: Mapping[str, Any], *, apply: bool, held_s: float, request_bytes: int,
                 elided: int, fell_back: bool, timings: Mapping[str, float] | None,
                 trace_meta: Mapping[str, Any] | None) -> dict[str, Any]:
    classifier = decision.get("classifier") or {}
    verdict = classifier.get("verdict") or {}
    needs = verdict.get("needs") or {}
    row: dict[str, Any] = {
        "action": decision["action"], "basis": decision["basis"],
        "target_route": decision["target_route"], "requested_model": decision["requested_model"],
        "held_s": round(held_s, 3), "request_bytes": request_bytes,
        "elided_messages": elided, "handoff_elided": decision.get("handoff_elided"),
        "fell_back_to_original": fell_back, "applied": bool(apply and not decision["body_unchanged"]),
    }
    if timings is not None:
        row["timings_s"] = {key: round(value, 3) for key, value in timings.items()}
    if classifier.get("recitation"):
        row["recitation"] = classifier["recitation"]
    if verdict:
        row["category"] = verdict.get("category")
        row["needs_raised"] = sorted(k for k, v in needs.items() if v is True)
        row["turn_kind"] = (verdict.get("current_task") or {}).get("kind")
    if classifier.get("fingerprint"):
        row["fingerprint"] = classifier["fingerprint"]
    if decision.get("error"):
        row["error"] = decision["error"]
    if decision.get("human_input") is not None:
        row["human_input"] = bool(decision["human_input"])
    if decision.get("guard"):
        row["guard"] = decision["guard"]
    if decision.get("unsupported_blocks"):
        row["unsupported_blocks"] = decision["unsupported_blocks"]
    for key in ("images_hidden", "documents_hidden", "attached"):
        if decision.get(key):
            row[key] = decision[key]
    source = decision.get("source") or {}
    if source.get("shape"):
        row["source_shape"] = source["shape"]
    if decision.get("decision_gate"):
        row["decision_gate"] = decision["decision_gate"]
    if trace_meta:
        row.update(trace_meta)
    return row


async def _response_body_bytes(response: Any) -> bytes:
    body = getattr(response, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    return b""


def _invoke_run_route(
    run_route: RunRoute,
    route: str,
    payload: dict[str, Any],
    headers: Mapping[str, str],
    *,
    internal_classifier: bool = False,
    offload_handoff: bool = False,
    request_class: str | None = None,
    retrim: Any = None,
    original_bytes: int | None = None,
) -> Awaitable[Any]:
    kwargs: dict[str, Any] = {
        "internal_classifier": internal_classifier,
        "offload_handoff": offload_handoff,
        "request_class": request_class,
    }
    if retrim is not None:
        kwargs["retrim"] = retrim
    if original_bytes is not None:
        kwargs["original_bytes"] = original_bytes
    try:
        return run_route(route, payload, headers, "anthropic", **kwargs)
    except TypeError:
        kwargs.pop("retrim", None)
        kwargs.pop("original_bytes", None)
        return run_route(route, payload, headers, "anthropic", **kwargs)


class Stage2Breaker:
    """Rolling ROI and failure circuit breaker for Stage-2 offload classification.

    Pauses expensive Stage-2 calls when consecutive classifier failures accumulate or when a full
    rolling window yields fewer than ``min_hit_rate`` offloads, while leaving Stage-1 and fast-path
    routing active. Automatically re-closes after ``cool_off_s`` seconds.
    """

    def __init__(
        self,
        *,
        window: int = 20,
        min_hit_rate: float = 0.05,
        max_consecutive_failures: int = 5,
        cool_off_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = max(1, int(window))
        self._min_hit_rate = max(0.0, float(min_hit_rate))
        self._max_failures = max(1, int(max_consecutive_failures))
        self._cool_off_s = max(0.0, float(cool_off_s))
        self._clock = clock
        self._recent: collections.deque[bool] = collections.deque(maxlen=self._window)
        self._failures = 0
        self._cool_until = 0.0
        self._last_reason: str | None = None

    def is_open(self) -> bool:
        now = self._clock()
        if self._cool_until > now:
            return True
        if self._cool_until:
            self._cool_until = 0.0
            self._failures = 0
            self._recent.clear()
            self._last_reason = None
        return False

    def record(self, *, offloaded: bool, failed: bool = False) -> None:
        self._recent.append(bool(offloaded))
        if failed:
            self._failures += 1
        else:
            self._failures = 0
        if self._cool_off_s <= 0:
            return
        if self._failures >= self._max_failures:
            self._cool_until = self._clock() + self._cool_off_s
            self._last_reason = "consecutive_failures"
        elif len(self._recent) >= self._window and (sum(self._recent) / len(self._recent)) < self._min_hit_rate:
            self._cool_until = self._clock() + self._cool_off_s
            self._last_reason = "low_roi"

    def view(self) -> dict[str, Any]:
        now = self._clock()
        open_now = self._cool_until > now
        return {
            "state": "cooling_off" if open_now else "closed",
            "off_for_s": max(0, round(self._cool_until - now)) if open_now else 0,
            "reason": self._last_reason if open_now else None,
            "consecutive_failures": self._failures,
            "window_calls": len(self._recent),
            "window_offloads": sum(self._recent),
        }


def build_runner(
    config: R.Config,
    *,
    pool: pool_mod.PreparationPool,
    record: Any = None,
    decision_gate: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
    policy_getter: Callable[[], Mapping[str, Any] | None] | None = None,
    hold_budget_s: float = 20.0,
    on_exact_tokens: Callable[[Mapping[str, str], dict[str, Any], int, int], None] | None = None,
    apply: bool = False,
    shadow: Callable[[dict[str, Any], bytes], None] | None = None,
    trace_metadata: Callable[[], Mapping[str, Any]] | None = None,
    shadow_tasks: set[asyncio.Task[Any]] | None = None,
    require_stage1_for_stage2: bool = False,
    max_stage2_probe_bytes: int | None = None,
    min_stage2_remaining_s: float = 4.0,
    stage2_breaker: Stage2Breaker | None = None,
    stage2_available: Callable[[], bool] | None = None,
) -> Callable[..., Awaitable[Any]]:
    """Return an async ``handle(payload, headers, body_bytes, run_route, *, is_disconnected=None, passthrough_when_kept=False)``."""
    if not isinstance(hold_budget_s, (int, float)) or isinstance(hold_budget_s, bool) or hold_budget_s <= 0:
        raise Invalid("invalid_hold_budget")
    tracked_shadows: set[asyncio.Task[Any]] = shadow_tasks if shadow_tasks is not None else set()

    def remember(decision: Mapping[str, Any], *, held_s: float, request_bytes: int, elided: int = 0,
                 fell_back: bool = False, timings: Mapping[str, float] | None = None) -> None:
        if record is not None:
            meta = trace_metadata() if callable(trace_metadata) else None
            record.append(_journal_row(decision, apply=apply, held_s=held_s, request_bytes=request_bytes,
                                       elided=elided, fell_back=fell_back, timings=timings, trace_meta=meta))

    def prepare(body_in: dict[str, Any], snapshot: R.Config, hdrs: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
        body_copy = copy.deepcopy(body_in)
        step = R.plan(body_copy, config=snapshot, headers=hdrs)
        return body_copy, step

    def finish(body_copy: dict[str, Any], snapshot: R.Config, step: Mapping[str, Any],
               answer: bytes) -> dict[str, Any]:
        verdict = loads(answer)
        return R.resolve(body_copy, config=snapshot, source=step["source"], response=verdict,
                         elided=step.get("elided") or [], budget_tokens=step.get("budget_tokens", R.UNSET))

    async def route_one(
        payload: dict[str, Any],
        headers: Mapping[str, str],
        body_bytes: int,
        run_route: RunRoute,
        *,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
        passthrough_when_kept: bool = False,
    ) -> Any:
        raw_class = (_header(headers, "x-claude-code-request-class") or "").strip().lower()
        if raw_class == "compaction":
            return None if passthrough_when_kept else await _invoke_run_route(
                run_route, str(payload.get("model") or ""), payload, headers)

        started = time.monotonic()
        deadline = started + float(hold_budget_s)
        timings: dict[str, float] = {"prepare": 0.0, "classify": 0.0, "resolve": 0.0}
        snapshot = copy.copy(config)
        budget = config.budget_tokens
        fast_budget = config.fast_path_budget_tokens if config._fast_path_budget_tokens is not None else budget
        snapshot._budget_tokens = budget
        snapshot._fast_path_budget_tokens = lambda: fast_budget

        async def run_before(fn: Callable[..., Any], *args: Any) -> Any:
            pool_mod.require_time(deadline)
            result = await pool.run(fn, *args, deadline=deadline)
            pool_mod.require_time(deadline)
            return result

        async def call_route(target_route: str, req_body: dict[str, Any], *, internal: bool = False,
                             handoff: bool = False, retrim: Any = None, enforce_deadline: bool = False) -> Any:
            if is_disconnected is not None and await is_disconnected():
                raise ClientDisconnect()
            if enforce_deadline:
                pool_mod.require_time(deadline)
            req_class = ("internal_classifier" if internal else "offload_handoff" if handoff else None)
            return await _invoke_run_route(
                run_route, target_route, req_body, headers,
                internal_classifier=internal, offload_handoff=handoff, request_class=req_class,
                retrim=retrim, original_bytes=body_bytes if handoff else None)

        async def keep_response() -> Any:
            if passthrough_when_kept:
                return None
            return await call_route(str(payload.get("model") or ""), payload)

        try:
            body, step = await run_before(prepare, payload, snapshot, dict(headers))
        except (Invalid, pool_mod.WorkExpired, pool_mod.WorkBusy) as exc:
            timings["prepare"] = time.monotonic() - started
            if record is not None:
                meta = trace_metadata() if callable(trace_metadata) else {}
                record.append({"action": "keep", "basis": "preparation_unavailable",
                               "held_s": round(timings["prepare"], 3), "request_bytes": body_bytes,
                               "applied": False, "error": type(exc).__name__,
                               "timings_s": {k: round(v, 3) for k, v in timings.items()}, **meta})
            return await keep_response()

        timings["prepare"] = time.monotonic() - started
        init_tok = step.get("initial_tokens")
        if (callable(on_exact_tokens) and getattr(init_tok, "exact", False)
                and isinstance(init_tok, int) and not isinstance(init_tok, bool) and init_tok > 0):
            try:
                on_exact_tokens(headers, body, int(init_tok), body_bytes)
            except Exception:  # noqa: BLE001 - ledger observation must never fail a request
                pass

        elided = len(step.get("elided") or [])
        if "final" in step:
            decision = step["final"]
        else:
            gate_meta: dict[str, Any] | None = None
            try:
                remaining_s = deadline - time.monotonic()
                if remaining_s <= 0:
                    raise pool_mod.WorkExpired()
                if callable(decision_gate):
                    gate_started = time.monotonic()
                    try:
                        gate_meta = await asyncio.wait_for(
                            decision_gate(step["probe"], remaining=min(remaining_s, 6.0)),
                            timeout=min(remaining_s, 6.0))
                    except Exception:  # noqa: BLE001 - gate is an optimization, never fails the request
                        gate_meta = None
                    finally:
                        timings["decision_gate"] = time.monotonic() - gate_started
                pool_mod.require_time(deadline)
                def gate_handoff(reason: str, summary: Any) -> dict[str, Any]:
                    try:
                        return R._handoff(
                            body, snapshot, "decision_gate:" + reason,
                            budget_tokens=step.get("budget_tokens", R.UNSET),
                            source=step.get("source"), decision_gate=summary)
                    except Invalid as h_exc:
                        return R._keep(
                            body, "handoff_unsafe:" + str(h_exc), source=step.get("source"),
                            error=str(h_exc), decision_gate=summary)

                if isinstance(gate_meta, dict) and gate_meta.get("verdict") == "keep":
                    decision = R._keep(
                        body, "decision_gate:" + str(gate_meta.get("reason") or "keep"),
                        source=step.get("source"),
                        decision_gate=gate_meta.get("summary") or {"reason": gate_meta.get("reason")})
                elif isinstance(gate_meta, dict) and gate_meta.get("verdict") == "offload":
                    gate_summary = gate_meta.get("summary") or {"reason": gate_meta.get("reason")}
                    resolve_started = time.monotonic()
                    try:
                        decision = await run_before(
                            gate_handoff, str(gate_meta.get("reason") or "offload"), gate_summary)
                    finally:
                        timings["resolve"] = time.monotonic() - resolve_started
                else:
                    pol = policy_getter() if callable(policy_getter) else None
                    og_cfg = (pol.get("offload_gate") or {}) if isinstance(pol, Mapping) else {}
                    s1_enabled = (True if not isinstance(pol, Mapping)
                                  else (bool(pol.get("enabled", True)) and bool(og_cfg.get("enabled", True))))
                    req_s1 = bool(og_cfg.get("require_stage1_for_stage2", require_stage1_for_stage2))
                    s1_passed = isinstance(gate_meta, dict) and gate_meta.get("verdict") == "pass_to_stage2"
                    remaining_s = deadline - time.monotonic()
                    skip_stage2_basis: str | None = None
                    if callable(decision_gate) and s1_enabled and req_s1 and not s1_passed:
                        skip_stage2_basis = "decision_gate:stage1_unavailable_skip_stage2"
                    elif stage2_breaker is not None and stage2_breaker.is_open():
                        skip_stage2_basis = "classifier_skipped:stage2_breaker_open"
                    elif callable(stage2_available) and not stage2_available():
                        skip_stage2_basis = "classifier_skipped:classifier_pool_unavailable"
                    elif remaining_s <= 0:
                        raise pool_mod.WorkExpired()
                    elif remaining_s < float(min_stage2_remaining_s):
                        skip_stage2_basis = "classifier_skipped:low_hold_budget"
                    elif (isinstance(max_stage2_probe_bytes, int) and max_stage2_probe_bytes > 0
                          and len(encoded(step["probe"])) > max_stage2_probe_bytes):
                        skip_stage2_basis = "classifier_skipped:probe_too_large"

                    if skip_stage2_basis is not None:
                        fb = (_DG.evaluate_stage2_fallback(gate_meta, policy=pol)
                              if s1_passed and time.monotonic() < deadline else None)
                        if fb is not None:
                            resolve_started = time.monotonic()
                            try:
                                decision = await run_before(gate_handoff, fb["reason"], fb["summary"])
                            finally:
                                timings["resolve"] += time.monotonic() - resolve_started
                        else:
                            decision = R._keep(body, skip_stage2_basis, source=step.get("source"))
                            if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                                decision["decision_gate"] = gate_meta["summary"]
                    else:
                        base_probe = step["probe"]
                        base_probe_meta = {
                            "elided": list(step.get("elided") or []),
                            "images_hidden": step.get("images_hidden") or 0,
                            "documents_hidden": step.get("documents_hidden") or 0,
                            "attached": step.get("attached") or 0,
                        }
                        probe_cache: dict[tuple[int | None, str], tuple[dict[str, Any] | None, dict[str, Any], str | None, bool]] = {
                            (None, ""): (base_probe, base_probe_meta, None, False),
                        }

                        def _apply_probe_meta(meta_obj: Mapping[str, Any]) -> None:
                            nonlocal elided
                            step["elided"] = list(meta_obj.get("elided") or [])
                            elided = len(step["elided"])
                            for key in ("images_hidden", "documents_hidden", "attached"):
                                step[key] = meta_obj.get(key) or 0

                        async def probe_retrim_cb(
                            cand_budget: int | None,
                            current_body: dict[str, Any],
                            cand_model: str | None = None,
                        ) -> tuple[dict[str, Any] | None, str | None, bool]:
                            if cand_budget is None:
                                step["probe"] = base_probe
                                _apply_probe_meta(base_probe_meta)
                                return base_probe, None, False
                            model_key = str(cand_model or "").split("(", 1)[0].strip()
                            cache_key = (cand_budget, model_key)
                            if cache_key not in probe_cache:
                                try:
                                    fitted = await run_before(
                                        lambda: R.retrim_probe_for_budget(
                                            body, snapshot, step, limit=cand_budget,
                                            model=model_key or None,
                                            base_probe=base_probe, base_meta=base_probe_meta))
                                except Invalid as exc:
                                    probe_cache[cache_key] = (None, base_probe_meta, str(exc), True)
                                except (pool_mod.WorkExpired, pool_mod.WorkBusy) as exc:
                                    probe_cache[cache_key] = (None, base_probe_meta, type(exc).__name__, True)
                                else:
                                    if fitted is None:
                                        probe_cache[cache_key] = (
                                            None, base_probe_meta, "probe_exceeds_candidate_budget", True)
                                    else:
                                        probe_cache[cache_key] = (fitted[0], fitted[1], None, True)
                            p_body, p_meta, p_err, p_counted = probe_cache[cache_key]
                            if p_err is None and p_body is not None:
                                step["probe"] = p_body
                                _apply_probe_meta(p_meta)
                            return p_body, p_err, p_counted

                        classify_started = time.monotonic()
                        try:
                            probe_resp = await asyncio.wait_for(
                                call_route(str(snapshot.classifier_route), step["probe"], internal=True,
                                           retrim=probe_retrim_cb, enforce_deadline=True),
                                timeout=remaining_s)
                            pool_mod.require_time(deadline)
                            status = getattr(probe_resp, "status_code", None)
                            if status == 400 and _route_error(probe_resp) == "too_long":
                                limit, reported = _too_long_numbers(probe_resp)
                                redo = None
                                if limit is not None and time.monotonic() < deadline:
                                    redo = await run_before(
                                        lambda: R.retrim_probe(body, snapshot, step, limit=limit,
                                                               reported_tokens=reported))
                                if redo is not None:
                                    probe_new, meta_new = redo
                                    step["probe"] = probe_new
                                    _apply_probe_meta(meta_new)
                                    remaining_s = deadline - time.monotonic()
                                    if remaining_s <= 0:
                                        raise pool_mod.WorkExpired()
                                    probe_resp = await asyncio.wait_for(
                                        call_route(str(snapshot.classifier_route), probe_new, internal=True,
                                                   enforce_deadline=True),
                                        timeout=remaining_s)
                                    pool_mod.require_time(deadline)
                                    status = getattr(probe_resp, "status_code", None)
                        finally:
                            timings["classify"] = time.monotonic() - classify_started
                        if status != 200:
                            raise Invalid("classifier_http_" + str(status))
                        answer_bytes = await _response_body_bytes(probe_resp)
                        resolve_started = time.monotonic()
                        try:
                            decision = await run_before(finish, body, snapshot, step, answer_bytes)
                        finally:
                            timings["resolve"] = time.monotonic() - resolve_started
                        if stage2_breaker is not None:
                            stage2_breaker.record(offloaded=(decision.get("action") == "offload"), failed=False)
                        if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                            decision["decision_gate"] = gate_meta["summary"]
            except TimeoutError:
                if stage2_breaker is not None:
                    stage2_breaker.record(offloaded=False, failed=True)
                decision = R.classifier_failed(body, source=step["source"], error="hold_budget_exhausted")
                if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                    decision["decision_gate"] = gate_meta["summary"]
            except pool_mod.WorkBusy:
                decision = R.classifier_failed(body, source=step["source"], error="preparation_pool_full")
                if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                    decision["decision_gate"] = gate_meta["summary"]
            except ClientDisconnect:
                raise
            except Exception as exc:  # noqa: BLE001
                if stage2_breaker is not None:
                    stage2_breaker.record(offloaded=False, failed=True)
                err_code = str(exc) if isinstance(exc, Invalid) and str(exc) else type(exc).__name__
                pol = policy_getter() if callable(policy_getter) else None
                fb = (_DG.evaluate_stage2_fallback(gate_meta, policy=pol)
                      if time.monotonic() < deadline else None)
                if fb is not None:
                    resolve_started = time.monotonic()
                    try:
                        decision = await run_before(gate_handoff, fb["reason"], fb["summary"])
                    except pool_mod.WorkExpired:
                        decision = R.classifier_failed(body, source=step["source"], error="hold_budget_exhausted")
                        if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                            decision["decision_gate"] = gate_meta["summary"]
                    except pool_mod.WorkBusy:
                        decision = R.classifier_failed(body, source=step["source"], error="preparation_pool_full")
                        if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                            decision["decision_gate"] = gate_meta["summary"]
                    except ClientDisconnect:
                        raise
                    except Exception as h_exc:  # noqa: BLE001
                        h_err = str(h_exc) if isinstance(h_exc, Invalid) and str(h_exc) else type(h_exc).__name__
                        decision = R.classifier_failed(body, source=step["source"], error=h_err)
                        if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                            decision["decision_gate"] = gate_meta["summary"]
                    finally:
                        timings["resolve"] += time.monotonic() - resolve_started
                else:
                    decision = R.classifier_failed(body, source=step["source"], error=err_code)
                    if isinstance(gate_meta, dict) and gate_meta.get("summary"):
                        decision["decision_gate"] = gate_meta["summary"]

        held = time.monotonic() - started
        handoff = bool(apply and not decision["body_unchanged"])
        served_fallback = False
        response: Any = None
        if handoff:
            initial_budget = step.get("budget_tokens", snapshot.budget_tokens)
            verdict = (decision.get("classifier") or {}).get("verdict")
            cache: dict[Any, tuple[dict[str, Any] | None, int, str | None]] = {
                initial_budget: (decision["body"], decision.get("handoff_elided") or 0, None)}
            state = {"budget": initial_budget, "body": decision["body"]}

            async def retrim_cb(cand_budget: int | None, current_body: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, bool]:
                counted = bool(cand_budget is not None and callable(snapshot.measure))
                if cand_budget == state["budget"]:
                    return current_body, None, counted
                if cand_budget not in cache:
                    try:
                        cand_body, count = await run_before(
                            lambda: R.retrim_handoff(body, snapshot, budget_tokens=cand_budget,
                                                     target_route=decision.get("target_route"), verdict=verdict))
                        cache[cand_budget] = (cand_body, count, None)
                    except Invalid as exc:
                        cache[cand_budget] = (None, 0, str(exc))
                    except (pool_mod.WorkExpired, pool_mod.WorkBusy) as exc:
                        cache[cand_budget] = (None, 0, type(exc).__name__)
                b, count, err = cache[cand_budget]
                if err is None:
                    state["budget"] = cand_budget
                    state["body"] = b
                    decision["handoff_elided"] = count
                return b, err, counted

            try:
                pool_mod.require_time(deadline)
                response = await call_route(
                    str(decision["target_route"]), decision["body"],
                    handoff=True, retrim=retrim_cb, enforce_deadline=True)
            except pool_mod.WorkExpired:
                prev_gate = decision.get("decision_gate")
                decision = R.classifier_failed(body, source=step.get("source"), error="hold_budget_exhausted")
                if prev_gate:
                    decision["decision_gate"] = prev_gate
                handoff = False
                response = await keep_response()

            if handoff:
                handoff_status = getattr(response, "status_code", 200)
                route_error = _route_error(response)
                if handoff_status == 400 and route_error == "too_long":
                    h_limit, h_reported = _too_long_numbers(response)
                    h_model = _too_long_model(response)
                    if h_limit is not None and h_limit == initial_budget:
                        sent_body = cache[initial_budget][0]
                        assert sent_body is not None
                        try:
                            cal = await run_before(
                                lambda: R.calibrate_handoff(
                                    body, snapshot, sent_body=sent_body, limit=h_limit,
                                    reported_tokens=h_reported, model=h_model,
                                    target_route=decision.get("target_route"), verdict=verdict))
                        except (Invalid, pool_mod.WorkExpired, pool_mod.WorkBusy):
                            cal = None
                        if cal is not None:
                            cal_body, cal_count, cal_budget = cal
                            decision["body"] = cal_body
                            decision["handoff_elided"] = cal_count
                            cal_cache: dict[Any, tuple[dict[str, Any] | None, int, str | None]] = {
                                cal_budget: (cal_body, cal_count, None)}
                            cal_state = {"budget": cal_budget}

                            async def cal_retrim(cand_budget: int | None, current_body: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, bool]:
                                eff = cal_budget if (cand_budget is None or cand_budget >= cal_budget) else cand_budget
                                if eff == cal_state["budget"]:
                                    return current_body, None, True
                                if eff not in cal_cache:
                                    try:
                                        cb, cc = await run_before(
                                            lambda: R.retrim_handoff(
                                                body, snapshot, budget_tokens=eff,
                                                target_route=decision.get("target_route"), verdict=verdict))
                                        cal_cache[eff] = (cb, cc, None)
                                    except Invalid as exc:
                                        cal_cache[eff] = (None, 0, str(exc))
                                    except (pool_mod.WorkExpired, pool_mod.WorkBusy) as exc:
                                        cal_cache[eff] = (None, 0, type(exc).__name__)
                                b, cnt, err = cal_cache[eff]
                                if err is None:
                                    cal_state["budget"] = eff
                                    decision["handoff_elided"] = cnt
                                return b, err, True

                            try:
                                response = await call_route(
                                    str(decision["target_route"]), cal_body,
                                    handoff=True, retrim=cal_retrim, enforce_deadline=True)
                            except pool_mod.WorkExpired:
                                pass
                            else:
                                handoff_status = getattr(response, "status_code", 200)
                                route_error = _route_error(response)
                if handoff_status != 200 or route_error:
                    response = await keep_response()
                    served_fallback = True
        else:
            response = await keep_response()

        for key in ("images_hidden", "documents_hidden", "attached"):
            if step.get(key):
                decision[key] = step[key]
        if step.get("human_input") is not None and "human_input" not in decision:
            decision["human_input"] = step["human_input"]
        remember(decision, held_s=held, request_bytes=body_bytes, elided=elided,
                 fell_back=served_fallback, timings=timings)

        if shadow is not None and decision["action"] == "offload" and not apply:
            shadow_body = dict(decision["body"])
            shadow_body["stream"] = False
            shadow_headers = dict(headers)

            async def _run_shadow() -> None:
                try:
                    cheap = await _invoke_run_route(
                        run_route, str(decision["target_route"]), shadow_body, shadow_headers
                    )
                    shadow(decision, await _response_body_bytes(cheap))
                except Exception as exc:  # noqa: BLE001
                    shadow(decision, b'{"shadow_error": "%s"}' % type(exc).__name__.encode())

            if passthrough_when_kept and response is None:
                task = asyncio.create_task(_run_shadow())
                tracked_shadows.add(task)

                def _shadow_done(t: asyncio.Task[Any]) -> None:
                    tracked_shadows.discard(t)
                    if not t.cancelled():
                        t.exception()

                task.add_done_callback(_shadow_done)
            else:
                await _run_shadow()
        return response

    async def handle(
        payload: dict[str, Any],
        headers: Mapping[str, str],
        body_bytes: int,
        run_route: RunRoute,
        *,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
        passthrough_when_kept: bool = False,
    ) -> Any:
        if is_disconnected is None:
            return await route_one(payload, headers, body_bytes, run_route,
                                   passthrough_when_kept=passthrough_when_kept)
        stop_watcher = asyncio.Event()

        async def watch_disconnect() -> None:
            while not stop_watcher.is_set():
                if await is_disconnected():
                    raise ClientDisconnect()
                try:
                    await asyncio.wait_for(stop_watcher.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass

        operation = asyncio.create_task(route_one(
            payload, headers, body_bytes, run_route,
            is_disconnected=is_disconnected, passthrough_when_kept=passthrough_when_kept))
        disconnected = asyncio.create_task(watch_disconnect())
        try:
            done, _ = await asyncio.wait({operation, disconnected}, return_when=asyncio.FIRST_COMPLETED)
            if disconnected in done:
                raise ClientDisconnect()
            return await operation
        finally:
            stop_watcher.set()
            operation.cancel()
            disconnected.cancel()
            await asyncio.gather(operation, disconnected, return_exceptions=True)

    async def drain_shadows(timeout: float = 3.0) -> bool:
        pending = [task for task in list(tracked_shadows) if not task.done()]
        if not pending:
            return True
        _, still_pending = await asyncio.wait(pending, timeout=max(0.0, float(timeout)))
        if still_pending:
            for task in still_pending:
                task.cancel()
            await asyncio.gather(*still_pending, return_exceptions=True)
            return False
        return True

    handle.shadow_tasks = tracked_shadows  # type: ignore[attr-defined]
    handle.drain_shadows = drain_shadows  # type: ignore[attr-defined]
    return handle


def describe() -> dict[str, Any]:
    """Static summary of the offload runtime implementation."""
    return {"version": VERSION, "router": R.VERSION,
            "streaming": "routed by holding the prompt before the first upstream byte"}
