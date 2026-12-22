"""Listwise LLM reranking through policy-ordered tiers: AI Studio, Antigravity via CPA, Vertex via Bifrost.

When every tier is cooling or failing the caller keeps its incoming order; keys are never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from mpcore.attempts import AttemptContext, CooldownLedger

from .grounding import TierAttemptError, cooldown_reason, remaining_cooldowns, run_tier_attempts
from .keys import BridgeKeys, KeySnapshot
from .policy import PolicyStore

_LOG = logging.getLogger("mpsearchrag.rerank")
_JSON_BLOCK = re.compile(r"\{.*\}", re.S)
_TIER_SCOPE = "rerank-tier"
_MODEL_SCOPE = "rerank-model"


def build_rerank_prompt(query: str, docs: list[str]) -> str:
    lines = []
    for index, doc in enumerate(docs):
        snippet = re.sub(r"\s+", " ", (doc or "").strip())
        if len(snippet) > 900:
            snippet = snippet[:897] + "..."
        lines.append(f"[{index}] {snippet}")
    count = len(docs)
    return (
        f"Query: {query}\n\n"
        f"Score EVERY passage [0..{count - 1}] from 0 (completely irrelevant) to 100 "
        f"(directly answers/defines the query with exact relevant details).\n"
        f"Return STRICT JSON only with exact length {count}: {{\"scores\": [int, ...]}}.\n\n"
        + "\n".join(lines)
    )


def parse_scores(text: str, expected: int) -> list[float] | None:
    """Scores aligned with the passages, clamped to 0..100 and scaled to 0..1; None if malformed."""
    if not text or expected <= 0:
        return None
    raw = text.strip()
    try:
        document = json.loads(raw)
    except ValueError:
        match = _JSON_BLOCK.search(raw)
        try:
            document = json.loads(match.group(0)) if match else None
        except ValueError:
            document = None
    if not isinstance(document, dict):
        return None
    scores = document.get("scores")
    if not isinstance(scores, list) or len(scores) != expected:
        return None
    parsed = []
    for score in scores:
        try:
            value = float(score)
        except (TypeError, ValueError):
            return None
        parsed.append(max(0.0, min(100.0, value)) / 100.0)
    return parsed


class RerankService:
    """Policy-driven reranking with tier and model cooldowns."""

    def __init__(self, policy: PolicyStore, keys: BridgeKeys, *, environ: Mapping[str, str],
                 client_factory: Callable[[], httpx.AsyncClient] = lambda: httpx.AsyncClient(http2=False),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._policy = policy
        self._keys = keys
        self._env = dict(environ)
        self._client_factory = client_factory
        self._clock = clock
        self.ledger = CooldownLedger(clock=clock)

    @staticmethod
    def _classify_http_status(tier: str, model: str, status: int, body: str, err_cd: float, quota_cd: float) -> TierAttemptError:
        if status in (401, 403):
            reason = "vk_inactive" if "inactive" in body.lower() else f"http_{status}"
            return TierAttemptError(f"{model}:{reason}", disposition="terminal_error", reason=reason,
                                    tier_cooldown=(_TIER_SCOPE, tier, min(err_cd, 120.0), reason))
        if status == 429:
            low = body.lower()
            daily = "daily limit" in low or "per day" in low or "quota" in low
            return TierAttemptError(f"{model}:429", reason="quota_429" if daily else "rate_429",
                                    cooldown_ttl=quota_cd if daily else err_cd)
        return TierAttemptError(f"{model}:http_{status}", reason=f"http_{status}", cooldown_ttl=err_cd)

    @staticmethod
    async def _gemini(client: httpx.AsyncClient, url: str, headers: dict[str, str], prompt: str, timeout: float,
                      structured: bool) -> tuple[int, str, str]:
        config: dict[str, Any] = {"temperature": 0.0, "maxOutputTokens": 512}
        if structured:
            config["responseMimeType"] = "application/json"
        response = await client.post(url, json={"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                                                "generationConfig": config}, headers=headers, timeout=timeout)
        if response.status_code >= 400:
            return response.status_code, "", response.text[:300]
        try:
            data = response.json()
        except ValueError:
            return 502, "", "bad_json"
        candidates = data.get("candidates") or [] if isinstance(data, dict) else []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates and isinstance(
            candidates[0], dict) else []
        return 200, "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip(), ""

    @staticmethod
    async def _anthropic(client: httpx.AsyncClient, url: str, headers: dict[str, str], model: str, prompt: str,
                         timeout: float) -> tuple[int, str, str]:
        response = await client.post(url, json={"model": model, "max_tokens": 512,
                                                "messages": [{"role": "user", "content": prompt}]},
                                     headers=headers, timeout=timeout)
        if response.status_code >= 400:
            return response.status_code, "", response.text[:300]
        try:
            data = response.json()
        except ValueError:
            return 502, "", "bad_json"
        blocks = data.get("content") or [] if isinstance(data, dict) else []
        return 200, "".join(str(b.get("text") or "") for b in blocks
                            if isinstance(b, dict) and b.get("type") == "text").strip(), ""

    async def _tier_plan(
        self,
        tier: str,
        policy: Mapping[str, Any],
        model_override: str | None,
        errors: list[str],
        *,
        key_snapshot: KeySnapshot | None = None,
    ) -> tuple[list[str], Callable[..., Any]] | None:
        models = [model_override] if model_override else list(policy.get(f"{tier}_models") or [])
        if tier == "aistudio":
            base = (self._env.get("AISTUDIO_BASE") or "http://host.docker.internal:2048").strip().rstrip("/")
            key = key_snapshot.aistudio_key if key_snapshot is not None else await asyncio.to_thread(self._keys.aistudio_key)
            if not base or not key:
                errors.append("aistudio:no_key")
                return None
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}", "x-goog-api-key": key}
            return models, lambda client, model, prompt, timeout: self._gemini(
                client, f"{base}/v1beta/models/{model}:generateContent", headers, prompt, timeout, True)
        if tier == "antigravity":
            base = (self._env.get("CPA_API_BASE") or "http://host.docker.internal:8317/v1").strip().rstrip("/")
            key = key_snapshot.cpa_key if key_snapshot is not None else await asyncio.to_thread(self._keys.cpa_key)
            if not base or not key:
                errors.append("antigravity:no_cpa_key")
                return None
            headers = {"Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"}
            return models, lambda client, model, prompt, timeout: self._anthropic(
                client, f"{base}/messages", headers, model, prompt, timeout)
        if tier == "gcp":
            base = (self._env.get("BIFROST_BASE") or "http://bifrost-gateway:8080").strip().rstrip("/")
            require = (self._env.get("GCP_REQUIRE_VK") or "1").strip().lower() not in ("0", "false", "no", "")
            vk = key_snapshot.vertex_vk if key_snapshot is not None else await asyncio.to_thread(self._keys.vertex_vk)
            if not base:
                errors.append("gcp:no_bifrost_base")
                return None
            if require and not vk:
                errors.append("gcp:gcp_no_virtual_key")
                return None
            headers = {"Content-Type": "application/json", **({"x-bf-vk": vk} if vk else {})}
            return models, lambda client, model, prompt, timeout: self._gemini(
                client, f"{base}/genai/v1beta/models/{model}:generateContent", headers, prompt, timeout, False)
        errors.append(f"{tier}:unknown_tier")
        return None

    async def rerank(
        self,
        query: str,
        docs: list[str],
        *,
        tier_override: str | None = None,
        model_override: str | None = None,
        policy_doc: Mapping[str, Any] | None = None,
        key_snapshot: KeySnapshot | None = None,
    ) -> dict[str, Any]:
        """{"ok", "scores" aligned with docs in 0..1 or None, "tier", "model", "errors"}."""
        resolved_policy = policy_doc if policy_doc is not None else await asyncio.to_thread(self._policy.get)
        policy = resolved_policy.get("rerank") or {}
        if not policy.get("enabled", True):
            return {"ok": False, "scores": None, "tier": "disabled", "model": "", "errors": ["rerank_disabled"]}
        if len(docs) <= 1:
            return {"ok": True, "scores": [1.0] * len(docs), "tier": "trivial", "model": "", "errors": []}
        timeout = float(policy.get("timeout_s") or 15.0)
        err_cd = float(policy.get("err_cooldown_s") or 180.0)
        quota_cd = float(policy.get("quota_cooldown_s") or 1800.0)
        order = [tier_override] if tier_override else list(policy.get("order") or ["aistudio", "antigravity", "gcp"])
        prompt = build_rerank_prompt(query, docs)
        errors: list[str] = []
        async with self._client_factory() as client:
            for tier in order:
                cooling = cooldown_reason(self.ledger, _TIER_SCOPE, tier)
                if cooling:
                    errors.append(f"{tier}:cooldown({cooling})")
                    continue
                plan = await self._tier_plan(tier, policy, model_override, errors, key_snapshot=key_snapshot)
                if plan is None:
                    continue
                models, call = plan
                if not models:
                    errors.append(f"{tier}:no_models")
                    continue

                async def _execute_model(model: str, ctx: AttemptContext, _tier: str = tier, _call: Callable[..., Any] = call) -> list[float]:
                    try:
                        code, text, error_text = await _call(client, model, prompt, timeout)
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        name = type(exc).__name__
                        raise TierAttemptError(f"{model}:connect_err", disposition="terminal_error", reason=name,
                                               tier_cooldown=(_TIER_SCOPE, _tier, 30.0, name)) from exc
                    except httpx.HTTPError as exc:
                        name = type(exc).__name__
                        raise TierAttemptError(f"{model}:{name}", reason=name, cooldown_ttl=err_cd) from exc
                    if code != 200:
                        raise self._classify_http_status(_tier, model, code, error_text, err_cd, quota_cd)
                    scores = parse_scores(text, len(docs))
                    if scores is None:
                        raise TierAttemptError(f"{model}:bad_scores_json", reason="bad_scores_json")
                    ctx.commit()
                    return scores

                outcome = await run_tier_attempts(models=models, model_scope=_MODEL_SCOPE,
                                                  model_key=lambda m, _tier=tier: f"{_tier}:{m}",
                                                  ledger=self.ledger, execute_model=_execute_model, clock=self._clock)
                errors.extend(outcome.errors)
                if outcome.ok:
                    return {"ok": True, "scores": outcome.value, "tier": tier, "model": outcome.model, "errors": errors}
        _LOG.info("rerank miss (%s)", ",".join(errors))
        return {"ok": False, "scores": None, "tier": "none", "model": "", "errors": errors}

    def status(
        self,
        *,
        policy_doc: Mapping[str, Any] | None = None,
        key_snapshot: KeySnapshot | None = None,
    ) -> dict[str, Any]:
        """Return reranker tier configuration, credential availability, and active cooldowns."""
        resolved_policy = policy_doc if policy_doc is not None else self._policy.get()
        policy = resolved_policy.get("rerank") or {}
        has_aistudio = bool(key_snapshot.aistudio_key if key_snapshot is not None else self._keys.aistudio_key())
        has_cpa = bool(key_snapshot.cpa_key if key_snapshot is not None else self._keys.cpa_key())
        has_vk = bool(key_snapshot.vertex_vk if key_snapshot is not None else self._keys.vertex_vk())
        tiers = self.ledger.snapshot(_TIER_SCOPE)

        def remaining(tier: str) -> float:
            return round(tiers.get(tier, {}).get("remaining_seconds", 0.0), 1)

        return {
            "enabled": bool(policy.get("enabled", True)),
            "provider": str(policy.get("provider") or "google"),
            "order": list(policy.get("order") or ["aistudio", "antigravity", "gcp"]),
            "aistudio": {"has_key": has_aistudio, "models": list(policy.get("aistudio_models") or []),
                         "cooldown_s": remaining("aistudio")},
            "antigravity": {"has_key": has_cpa,
                            "models": list(policy.get("antigravity_models") or []),
                            "cooldown_s": remaining("antigravity")},
            "gcp": {"has_vk": has_vk, "models": list(policy.get("gcp_models") or []),
                    "cooldown_s": remaining("gcp")},
            "model_cooldowns_s": remaining_cooldowns(self.ledger, _MODEL_SCOPE),
        }
