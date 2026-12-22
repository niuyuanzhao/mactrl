"""Google Search grounding in policy order: AI Studio playground, then Vertex through Bifrost.

Model names come only from the policy file; an empty list makes that tier report `<tier>_no_models`.
Keys and virtual keys are never logged or returned.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from mpcore.attempts import (
    AttemptCandidate,
    AttemptContext,
    AttemptDecision,
    AttemptExecutor,
    CooldownLedger,
)

from .keys import BridgeKeys, KeySnapshot
from .policy import PolicyStore

_LOG = logging.getLogger("mpsearchrag.grounding")
_SYSTEM_INSTRUCTION = (
    "You are a web search grounding retriever. For every query, ALWAYS invoke "
    "Google Search (google_search) to discover authoritative primary web pages, "
    "official documentation, papers, or reference articles. Write a concise 2-4 "
    "sentence summary grounded strictly in the retrieved search results."
)
_REDIRECTS = (301, 302, 303, 307, 308)
_REDIRECT_CACHE_MAX = 2048
_REDIRECT_CACHE_TTL_S = 3600.0
_AISTUDIO_MODEL = "grounding-aistudio-model"
_AISTUDIO_CONN = "grounding-aistudio-connection"
_GCP_MODEL = "grounding-gcp-model"
_GCP_TIER = "grounding-gcp"
_TIER_KEY = "tier"


def cooldown_reason(ledger: CooldownLedger, scope: str, key: str) -> str:
    """Empty while admitted, else the recorded cooldown reason."""
    status = ledger.check(scope, key)
    return "" if status.allowed else (status.reason or "cooldown")


def remaining_cooldowns(ledger: CooldownLedger, scope: str) -> dict[str, float]:
    """Seconds left per cooling key in a scope, rounded to 0.1 s."""
    return {key: round(entry["remaining_seconds"], 1) for key, entry in ledger.snapshot(scope).items()
            if entry["remaining_seconds"] > 0}


class TierAttemptError(Exception):
    """Structured non-accepted outcome from a provider attempt inside ``run_tier_attempts``."""

    def __init__(self, error_entry: str, *, disposition: str = "next_candidate", reason: str | None = None,
                 cooldown_ttl: float | None = None, tier_cooldown: tuple[str, str, float, str] | None = None) -> None:
        super().__init__(error_entry)
        self.error_entry, self.disposition = error_entry, disposition
        self.reason, self.cooldown_ttl, self.tier_cooldown = reason or error_entry, cooldown_ttl, tier_cooldown


@dataclass(frozen=True)
class TierAttemptOutcome:
    """Outcome of running ordered models in one provider tier over ``AttemptExecutor``."""

    ok: bool
    value: Any = None
    model: str = ""
    errors: list[str] = field(default_factory=list)


async def run_tier_attempts(
    *, models: Sequence[str], model_scope: str, model_key: Callable[[str], str], ledger: CooldownLedger,
    execute_model: Callable[[str, AttemptContext], Awaitable[Any]], max_dispatches: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> TierAttemptOutcome:
    """Run one provider tier's models over ``AttemptExecutor`` with generation-fenced cooldowns."""
    errors: list[str] = []
    dispatched = 0
    model_by_id: dict[str, str] = {}
    candidates: list[AttemptCandidate] = []
    for model in models:
        cand_id = model_key(model)
        if cand_id in model_by_id:
            continue
        model_by_id[cand_id] = model

        async def _run_one(ctx: AttemptContext, _model: str = model) -> Any:
            nonlocal dispatched
            if max_dispatches is not None and dispatched >= max_dispatches:
                raise TierAttemptError("", disposition="terminal_error", reason="dispatch_cap")
            dispatched += 1
            return await execute_model(_model, ctx)

        candidates.append(AttemptCandidate(id=cand_id, scope=model_scope, execute=_run_one))

    def _classify(exc: Exception, _cand: AttemptCandidate, _ctx: AttemptContext) -> AttemptDecision:
        if not isinstance(exc, TierAttemptError):
            raise exc
        if exc.error_entry:
            errors.append(exc.error_entry)
        if exc.tier_cooldown is not None:
            t_scope, t_key, t_ttl, t_reason = exc.tier_cooldown
            ledger.record_failure(t_scope, t_key, reason=t_reason, ttl_seconds=t_ttl)
        record_cd = exc.cooldown_ttl is not None and exc.cooldown_ttl > 0.0
        return AttemptDecision(disposition=exc.disposition, reason=exc.reason,  # type: ignore[arg-type]
                               cooldown_ttl=exc.cooldown_ttl if record_cd else None, record_cooldown=record_cd)

    outcome = await AttemptExecutor().execute(candidates, classify_error=_classify, ledger=ledger, clock=clock)
    ordered_errors: list[str] = []
    failed_iter = iter(errors)
    for rec in outcome.records:
        model_name = model_by_id.get(rec.candidate_id, rec.candidate_id)
        if rec.status == "skipped_cooldown":
            ordered_errors.append(f"{model_name}:cooldown({rec.reason or 'cooldown'})")
        elif rec.status == "failed" and rec.reason != "dispatch_cap":
            if entry := next(failed_iter, ""):
                ordered_errors.append(entry)
    ordered_errors.extend(failed_iter)
    if outcome.ok and outcome.winning_candidate is not None:
        return TierAttemptOutcome(True, outcome.value, model_by_id.get(outcome.winning_candidate, outcome.winning_candidate), ordered_errors)
    return TierAttemptOutcome(False, errors=ordered_errors)


def env_flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def is_safe_public_url(url: str, *, allow_private: bool) -> bool:
    """http(s) URL with a public-looking host; private, loopback and single-label hosts are rejected."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    host = (parts.hostname or "").strip().lower()
    if not host:
        return False
    if allow_private:
        return True
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
                or ip.is_unspecified)


@dataclass
class GroundedCandidate:
    url: str
    title: str
    snippet: str
    engine: str
    rank: int


@dataclass
class GroundingResult:
    ok: bool
    tier: str = "none"
    model: str = ""
    queries: list[str] = field(default_factory=list)
    summary: str = ""
    candidates: list[GroundedCandidate] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def build_grounding_payload(query: str, language: str | None = None) -> dict[str, Any]:
    prompt = f"Search query: {query}"
    if language and language.lower() not in ("all", "auto", ""):
        prompt = f"Search query (preferred language {language}): {query}"
    return {
        "systemInstruction": {"parts": [{"text": _SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 640},
    }


def extract_grounding_parts(data: dict[str, Any]) -> tuple[list[str], list[tuple[str, str]], dict[int, list[str]], str]:
    """(search queries, chunk (uri, title) list, chunk index -> supporting segments, summary text)."""
    candidates = data.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        return [], [], {}, ""
    first = candidates[0]
    parts = (first.get("content") or {}).get("parts") or []
    summary = " ".join(str(p.get("text") or "").strip() for p in parts if isinstance(p, dict) and p.get("text")).strip()
    metadata = first.get("groundingMetadata") or first.get("grounding_metadata") or {}
    if not isinstance(metadata, dict):
        return [], [], {}, summary
    raw_queries = metadata.get("webSearchQueries") or metadata.get("web_search_queries") or []
    queries = [str(q).strip() for q in raw_queries if isinstance(q, str) and q.strip()]
    chunks: list[tuple[str, str]] = []
    for chunk in metadata.get("groundingChunks") or metadata.get("grounding_chunks") or []:
        web = chunk.get("web") if isinstance(chunk, dict) else None
        if not isinstance(web, dict):
            chunks.append(("", ""))
            continue
        chunks.append((str(web.get("uri") or web.get("url") or "").strip(), str(web.get("title") or "").strip()))
    supports: dict[int, list[str]] = {}
    for support in metadata.get("groundingSupports") or metadata.get("grounding_supports") or []:
        if not isinstance(support, dict):
            continue
        segment = support.get("segment") or {}
        text = str(segment.get("text") or "").strip() if isinstance(segment, dict) else ""
        if not text:
            continue
        for index in support.get("groundingChunkIndices") or support.get("grounding_chunk_indices") or []:
            if isinstance(index, int) and 0 <= index < len(chunks):
                bucket = supports.setdefault(index, [])
                if text not in bucket:
                    bucket.append(text)
    return queries, chunks, supports, summary


class GroundingService:
    """Policy-ordered grounding tiers with per-model and per-connection cooldowns."""

    def __init__(self, policy: PolicyStore, keys: BridgeKeys, *, environ: Mapping[str, str],
                 client_factory: Callable[[], httpx.AsyncClient] = lambda: httpx.AsyncClient(http2=False),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._policy = policy
        self._keys = keys
        self._env = dict(environ)
        self._tier_bases = {
            "aistudio": (self._env.get("AISTUDIO_BASE") or "http://host.docker.internal:2048").strip(),
            "gcp": (self._env.get("BIFROST_BASE") or "http://bifrost-gateway:8080").strip(),
        }
        self._client_factory = client_factory
        self._clock = clock
        self.ledger = CooldownLedger(clock=clock)
        self._redirects: OrderedDict[str, tuple[str, float]] = OrderedDict()

    @property
    def _allow_private(self) -> bool:
        return env_flag(self._env, "GROUNDING_ALLOW_PRIVATE", False)

    def _require_vk(self) -> bool:
        return (self._env.get("GCP_REQUIRE_VK") or "1").strip().lower() not in ("0", "false", "no", "")

    def _cool(self, scope: str, key: str, seconds: float, reason: str) -> None:
        self.ledger.record_failure(scope, key, reason=reason, ttl_seconds=seconds)

    def _is_redirect_wrapper(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        host = (parts.hostname or "").lower()
        if host == "vertexaisearch.cloud.google.com":
            return True
        if "grounding-api-redirect" in (parts.path or "").lower():
            if host.endswith((".google.com", ".googleapis.com")):
                return True
            if self._allow_private and host in ("127.0.0.1", "localhost"):
                return True
        return False

    def _safe(self, url: str) -> bool:
        return is_safe_public_url(url, allow_private=self._allow_private)

    async def _resolve_redirect(self, client: httpx.AsyncClient, url: str, timeout: float) -> str:
        now = self._clock()
        cached = self._redirects.get(url)
        if cached and cached[1] > now:
            self._redirects.move_to_end(url)
            return cached[0]
        current = url
        if not self._is_redirect_wrapper(current):
            return current if self._safe(current) else ""
        for _ in range(4):
            if not self._is_redirect_wrapper(current):
                break
            location = ""
            try:
                response = await client.head(current, follow_redirects=False, timeout=timeout)
                if response.status_code in (400, 405, 501):
                    async with client.stream("GET", current, follow_redirects=False, timeout=timeout) as streamed:
                        if streamed.status_code in _REDIRECTS:
                            location = (streamed.headers.get("location") or "").strip()
                elif response.status_code in _REDIRECTS:
                    location = (response.headers.get("location") or "").strip()
                else:
                    break
            except httpx.HTTPError:
                return ""
            if not location:
                break
            if location.startswith("//"):
                location = "https:" + location
            elif location.startswith("/"):
                parts = urlsplit(current)
                location = f"{parts.scheme}://{parts.netloc}{location}"
            if not self._safe(location):
                return ""
            current = location
        if self._is_redirect_wrapper(current) or not self._safe(current):
            return ""
        self._redirects[url] = (current, now + _REDIRECT_CACHE_TTL_S)
        self._redirects.move_to_end(url)
        while len(self._redirects) > _REDIRECT_CACHE_MAX:
            self._redirects.popitem(last=False)
        return current

    async def resolve_chunk_urls(self, client: httpx.AsyncClient, chunks: list[tuple[str, str]],
                                 supports: dict[int, list[str]], *, engine: str, summary: str,
                                 timeout: float) -> list[GroundedCandidate]:
        """Resolve grounding redirect wrappers to public URLs and attach their supporting segments."""
        gate = asyncio.Semaphore(8)

        async def resolve(index: int, uri: str, title: str) -> tuple[int, str, str]:
            if not uri:
                return index, "", title
            if self._is_redirect_wrapper(uri):
                async with gate:
                    return index, await self._resolve_redirect(client, uri, timeout), title
            return index, uri if self._safe(uri) else "", title

        resolved = await asyncio.gather(*(resolve(i, uri, title) for i, (uri, title) in enumerate(chunks)))
        found: list[GroundedCandidate] = []
        seen: set[str] = set()
        for index, final, title in resolved:
            if not final or final in seen:
                continue
            seen.add(final)
            snippet = " ".join(supports.get(index) or []).strip() or (summary[:500] if summary else "")
            if len(snippet) > 950:
                snippet = snippet[:949].rstrip() + "…"
            found.append(GroundedCandidate(url=final, title=title or urlsplit(final).hostname or final,
                                           snippet=snippet, engine=engine, rank=len(found)))
        return found

    async def _accept(self, client: httpx.AsyncClient, response: httpx.Response, model: str, tier: str,
                      redirect_timeout: float) -> tuple[GroundingResult | None, str]:
        try:
            data = response.json()
        except ValueError:
            return None, f"{model}:bad_json"
        queries, chunks, supports, summary = extract_grounding_parts(data if isinstance(data, dict) else {})
        if not any(uri for uri, _ in chunks):
            return None, f"{model}:no_grounding_chunks"
        candidates = await self.resolve_chunk_urls(client, chunks, supports, engine=f"google-grounding:{tier}:{model}",
                                                   summary=summary, timeout=redirect_timeout)
        if not candidates:
            return None, f"{model}:no_resolvable_urls"
        return GroundingResult(ok=True, tier=tier, model=model, queries=queries, summary=summary,
                               candidates=candidates, errors=[]), ""

    async def _search_tier(self, client: httpx.AsyncClient, tier: str, query: str, language: str | None, *,
                           policy_doc: Mapping[str, Any] | None = None, key_snapshot: KeySnapshot | None = None) -> GroundingResult:
        policy = (policy_doc if policy_doc is not None else await asyncio.to_thread(self._policy.get)).get("grounding") or {}
        base = self._tier_bases[tier].rstrip("/")
        if tier == "aistudio":
            key = key_snapshot.aistudio_key if key_snapshot is not None else await asyncio.to_thread(self._keys.aistudio_key)
            if not base or not key:
                return GroundingResult(ok=False, errors=["aistudio_no_base" if not base else "aistudio_no_key"])
            if reason := cooldown_reason(self.ledger, _AISTUDIO_CONN, _TIER_KEY):
                return GroundingResult(ok=False, errors=[f"aistudio_cooldown:{reason}"])
            models = list(policy.get("aistudio_models") or [])
            if not models:
                return GroundingResult(ok=False, errors=["aistudio_no_models"])
            max_attempts: int | None = int(policy.get("aistudio_max_attempts") or 3)
            timeout = float(policy.get("aistudio_timeout_s") or 15.0)
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}", "x-goog-api-key": key}
            url_tpl = f"{base}/v1beta/models/{{model}}:generateContent"
            model_scope, tier_scope, err_cd = _AISTUDIO_MODEL, _AISTUDIO_CONN, 180.0
        else:
            vk = key_snapshot.vertex_vk if key_snapshot is not None else await asyncio.to_thread(self._keys.vertex_vk)
            if reason := cooldown_reason(self.ledger, _GCP_TIER, _TIER_KEY):
                return GroundingResult(ok=False, errors=[f"gcp_cooldown:{reason}"])
            if not base or (self._require_vk() and not vk):
                return GroundingResult(ok=False, errors=["gcp_no_bifrost_base" if not base else "gcp_no_virtual_key"])
            models = list(policy.get("gcp_models") or [])
            if not models:
                return GroundingResult(ok=False, errors=["gcp_no_models"])
            max_attempts, timeout = None, float(policy.get("gcp_timeout_s") or 20.0)
            headers = {"Content-Type": "application/json", **({"x-bf-vk": vk} if vk else {})}
            url_tpl = f"{base}/genai/v1beta/models/{{model}}:generateContent"
            model_scope, tier_scope, err_cd = _GCP_MODEL, _GCP_TIER, 120.0

        redirect_timeout = float(policy.get("redirect_timeout_s") or 5.0)
        payload = build_grounding_payload(query, language)

        async def _execute_model(model: str, ctx: AttemptContext) -> GroundingResult:
            try:
                response = await client.post(url_tpl.format(model=model), json=payload, headers=headers, timeout=timeout)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                name = type(exc).__name__
                raise TierAttemptError(f"{model}:connect_err({name})", disposition="terminal_error", reason=name,
                                       tier_cooldown=(tier_scope, _TIER_KEY, 30.0, name)) from exc
            except httpx.HTTPError as exc:
                name = type(exc).__name__
                raise TierAttemptError(f"{model}:{name}", reason=name, cooldown_ttl=err_cd) from exc
            if tier == "aistudio" and response.status_code in (401, 403):
                code = f"http_{response.status_code}"
                raise TierAttemptError(f"{model}:{code}", disposition="terminal_error", reason=code,
                                       tier_cooldown=(tier_scope, _TIER_KEY, 60.0, code))
            if tier == "gcp" and response.status_code == 403:
                code = "vk_inactive" if "inactive" in response.text[:300].lower() else "http_403"
                raise TierAttemptError(f"{model}:{code}", disposition="terminal_error", reason=code,
                                       tier_cooldown=(tier_scope, _TIER_KEY, 120.0, code))
            if response.status_code == 429:
                if tier == "aistudio":
                    body = response.text[:400].lower()
                    daily = "daily limit" in body or "per day" in body or "quota" in body
                    ttl, cd_reason = (1800.0, "quota_429") if daily else (180.0, "rate_429")
                else:
                    ttl, cd_reason = 120.0, "quota_429"
                raise TierAttemptError(f"{model}:429", reason=cd_reason, cooldown_ttl=ttl)
            if response.status_code >= 400:
                code = f"http_{response.status_code}"
                raise TierAttemptError(f"{model}:{code}", reason=code, cooldown_ttl=err_cd)
            accepted, reject_err = await self._accept(client, response, model, tier, redirect_timeout)
            if accepted is None:
                raise TierAttemptError(reject_err, reason=reject_err)
            ctx.commit()
            return accepted

        outcome = await run_tier_attempts(models=models, model_scope=model_scope, model_key=lambda m: m,
                                          ledger=self.ledger, execute_model=_execute_model,
                                          max_dispatches=max_attempts, clock=self._clock)
        if outcome.ok and isinstance(outcome.value, GroundingResult):
            outcome.value.errors = outcome.errors
            return outcome.value
        return GroundingResult(ok=False, tier="none", errors=outcome.errors)

    async def search_aistudio(self, client: httpx.AsyncClient, query: str, language: str | None, *,
                              policy_doc: Mapping[str, Any] | None = None, key_snapshot: KeySnapshot | None = None) -> GroundingResult:
        """Run Google Search grounding against the AI Studio playground tier."""
        return await self._search_tier(client, "aistudio", query, language, policy_doc=policy_doc, key_snapshot=key_snapshot)

    async def search_gcp(self, client: httpx.AsyncClient, query: str, language: str | None, *,
                         policy_doc: Mapping[str, Any] | None = None, key_snapshot: KeySnapshot | None = None) -> GroundingResult:
        """Run Google Search grounding against the Vertex/Bifrost GCP tier."""
        return await self._search_tier(client, "gcp", query, language, policy_doc=policy_doc, key_snapshot=key_snapshot)

    async def search(
        self,
        query: str,
        *,
        language: str | None = None,
        source_mode: str = "auto",
        policy_doc: Mapping[str, Any] | None = None,
        key_snapshot: KeySnapshot | None = None,
    ) -> GroundingResult:
        """Try tiers in policy order for the requested source mode; the first grounded hit wins."""
        mode = (source_mode or "auto").strip().lower()
        if mode == "searxng":
            return GroundingResult(ok=False, tier="skipped", errors=["skipped_by_mode"])
        resolved_policy = policy_doc if policy_doc is not None else await asyncio.to_thread(self._policy.get)
        order = list((resolved_policy.get("grounding") or {}).get("order") or ["aistudio", "gcp"])
        errors: list[str] = []
        async with self._client_factory() as client:
            for tier in order:
                if tier == "aistudio" and mode in ("auto", "grounding", "aistudio"):
                    found = await self.search_aistudio(client, query, language, policy_doc=resolved_policy,
                                                       key_snapshot=key_snapshot)
                    if found.ok:
                        _LOG.info("aistudio hit model=%s urls=%d", found.model, len(found.candidates))
                        return found
                    errors.extend(found.errors)
                    if mode == "aistudio":
                        return GroundingResult(ok=False, tier="none", errors=errors)
                elif tier == "gcp" and mode in ("auto", "grounding", "gcp"):
                    found = await self.search_gcp(client, query, language, policy_doc=resolved_policy,
                                                  key_snapshot=key_snapshot)
                    if found.ok:
                        _LOG.info("gcp hit model=%s urls=%d", found.model, len(found.candidates))
                        found.errors = errors + found.errors
                        return found
                    errors.extend(found.errors)
        _LOG.info("grounding miss (%s)", ",".join(errors))
        return GroundingResult(ok=False, tier="none", errors=errors)

    def _remaining(self, scope: str) -> dict[str, float]:
        return remaining_cooldowns(self.ledger, scope)

    def status(
        self,
        *,
        policy_doc: Mapping[str, Any] | None = None,
        key_snapshot: KeySnapshot | None = None,
    ) -> dict[str, Any]:
        """Return grounding tier configuration, credential availability, and active cooldowns."""
        resolved_policy = policy_doc if policy_doc is not None else self._policy.get()
        policy = resolved_policy.get("grounding") or {}
        has_aistudio = bool(key_snapshot.aistudio_key if key_snapshot is not None else self._keys.aistudio_key())
        has_vk = bool(key_snapshot.vertex_vk if key_snapshot is not None else self._keys.vertex_vk())
        gcp_tier = self.ledger.snapshot(_GCP_TIER).get(_TIER_KEY, {})
        return {
            "order": list(policy.get("order") or ["aistudio", "gcp", "searxng"]),
            "aistudio": {
                "base": self._tier_bases["aistudio"],
                "has_key": has_aistudio,
                "models": list(policy.get("aistudio_models") or []),
                "conn_cooldown_s": self._remaining(_AISTUDIO_CONN).get(_TIER_KEY, 0.0),
                "model_cooldowns_s": self._remaining(_AISTUDIO_MODEL),
            },
            "gcp": {
                "base": self._tier_bases["gcp"],
                "has_vk": has_vk,
                "require_vk": self._require_vk(),
                "models": list(policy.get("gcp_models") or []),
                "cooldown_s": self._remaining(_GCP_TIER).get(_TIER_KEY, 0.0),
                "cooldown_reason": (gcp_tier.get("reason") or "") if gcp_tier.get("remaining_seconds", 0) > 0 else "",
                "model_cooldowns_s": self._remaining(_GCP_MODEL),
            },
            "redirect_cache_entries": len(self._redirects),
        }
