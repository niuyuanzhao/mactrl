"""SearXNG-protocol bridge: grounded search with RAG, OpenAI-style embeddings and listwise rerank.

Endpoints: GET /search, GET /healthz, GET /search/status, POST /v1/embeddings, POST /v1/rerank,
GET /v1/models, and every other GET/POST path proxied to SearXNG.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .documents import (
    LEXICAL_EMBED_MODEL,
    Chunk,
    EmbeddingUnavailable,
    RagPipeline,
    RagSettings,
    bind_dataclass_env,
    cosine_topk,
)
from .grounding import GroundingResult, GroundingService
from .keys import BridgeKeys, KeySnapshot
from .policy import PolicyStore
from .rerank import RerankService

_LOG = logging.getLogger("mpsearchrag.server")
_LOG_ROOT = "mpsearchrag"
_LOG_FORMAT = "%(levelname)s [%(name)s] %(message)s"
_TRACKING = frozenset({"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid",
                       "yclid", "mc_cid", "mc_eid"})
_H1 = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_SOURCE_MODES = ("auto", "grounding", "aistudio", "gcp", "searxng")
_FORWARD = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}

Candidate = tuple[str, str, str, str]


def ensure_log_handler(stream: TextIO | None = None) -> logging.Handler | None:
    """Emit mpsearchrag records at INFO and above unless a handler on the logger or an ancestor exists.

    uvicorn configures only its own loggers, so without a handler the bridge's INFO lines would reach
    logging.lastResort, which drops everything below WARNING. Returns the installed handler, or None
    when an existing handler (and the operator's levels) already decide where records go.
    """
    logger = logging.getLogger(_LOG_ROOT)
    if logger.hasHandlers():
        return None
    handler = logging.StreamHandler(sys.stderr if stream is None else stream)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    logger.addHandler(handler)
    if logger.level == logging.NOTSET:
        logger.setLevel(logging.INFO)
    return handler


_BRIDGE_ENV_SPEC: dict[str, str | tuple[str, Callable[[str | None, Any], Any]]] = {
    "searxng_upstream": ("SEARXNG_UPSTREAM", lambda raw, default: (raw or default).rstrip("/")),
    "top_k": "TOP_K",
    "fetch_top_n": "FETCH_TOP_N",
    "pipeline_timeout_s": "PIPELINE_TIMEOUT_S",
    "max_chunks_per_doc": "MAX_CHUNKS_PER_DOC",
    "max_total_chunks": "MAX_TOTAL_CHUNKS",
    "max_chunks_per_source": "MAX_CHUNKS_PER_SOURCE",
    "policy_file": ("SEARXNG_RAG_POLICY_FILE", lambda raw, default: Path((raw or str(default)).strip())),
}


@dataclass(frozen=True)
class BridgeConfig:
    """Process-level bridge server limits and upstream paths."""

    searxng_upstream: str = "http://searxng:8080"
    top_k: int = 6
    fetch_top_n: int = 10
    pipeline_timeout_s: float = 45.0
    max_chunks_per_doc: int = 8
    max_total_chunks: int = 60
    max_chunks_per_source: int = 2
    policy_file: Path = Path("/etc/searxng-rag/policy.json")

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> BridgeConfig:
        """Bind environment variables onto BridgeConfig using dataclass field defaults."""
        return bind_dataclass_env(cls, env, _BRIDGE_ENV_SPEC)


def normalize_url(url: str) -> str:
    """Lower-case scheme and host, drop tracking parameters, fragment and a bare root path."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return (url or "").strip()
    if not parts.scheme or not parts.netloc:
        return (url or "").strip()
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in _TRACKING]
    path = "" if (parts.path or "/") == "/" else parts.path
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query, doseq=True), ""))


def looks_like_domain_only(title: str) -> bool:
    text = (title or "").strip()
    return bool(text) and "." in text and " " not in text and "/" not in text


def enrich_title(title: str, markdown: str) -> str:
    """Replace a bare-domain title with the document's first H1, keeping the domain in parentheses."""
    text = (title or "").strip()
    if not looks_like_domain_only(text) or not markdown:
        return text
    match = _H1.search(markdown[:2000])
    if match:
        heading = re.sub(r"[*_`\[\]]+", "", match.group(1)).strip()
        if 3 <= len(heading) <= 120 and heading.lower() != text.lower():
            return f"{heading} ({text})"
    return text


def truncate_for_display(text: str, max_chars: int = 900) -> str:
    text = text.strip()
    return text if len(text) <= max_chars else text[:max_chars - 1].rstrip() + "…"


def diversify_by_source(chunks: list[Chunk], per_source: int, limit: int) -> list[Chunk]:
    picked: list[Chunk] = []
    leftover: list[Chunk] = []
    counts: dict[str, int] = {}
    for chunk in chunks:
        if counts.get(chunk.source_url, 0) < per_source:
            counts[chunk.source_url] = counts.get(chunk.source_url, 0) + 1
            picked.append(chunk)
            if len(picked) >= limit:
                return picked
        else:
            leftover.append(chunk)
    return picked + leftover[:max(0, limit - len(picked))]


def interleave_cap(documents: list[list[Chunk]], max_total: int) -> list[Chunk]:
    """Round-robin across documents until max_total chunks are taken (all chunks when within the cap)."""
    if max_total <= 0 or sum(len(doc) for doc in documents) <= max_total:
        return [chunk for doc in documents for chunk in doc]
    out: list[Chunk] = []
    index = 0
    while len(out) < max_total:
        progressed = False
        for doc in documents:
            if index < len(doc):
                out.append(doc[index])
                progressed = True
                if len(out) >= max_total:
                    break
        if not progressed:
            break
        index += 1
    return out


def _encode_result(
    url: str,
    title: str,
    content: str,
    engine: str,
    *,
    ranked: bool = False,
    chunk_index: int = 0,
) -> dict[str, Any]:
    """Encode a ranked chunk or unranked fallback candidate into a SearXNG-protocol result dict."""
    if ranked:
        if chunk_index > 0:
            title = f"{title} (#{chunk_index})"
        label = ("google-grounding(aistudio)+rag" if engine.startswith("google-grounding:aistudio") else
                 "google-grounding(gcp)+rag" if engine.startswith("google-grounding:gcp") else "searxng-rag")
        body = truncate_for_display(content)
    else:
        label = engine or "searxng"
        body = content
    return {"url": url, "title": title, "content": body, "engine": label, "category": "general"}


def merge_candidates(grounded: GroundingResult | None, raw: dict[str, Any] | None, limit: int) -> list[Candidate]:
    """Grounded URLs first, then SearXNG results, deduplicated by normalized URL, up to limit."""
    merged: list[Candidate] = []
    positions: dict[str, int] = {}

    def _add(url: str, title: str, snippet: str, engine: str, *, enrich: bool) -> bool:
        key = normalize_url(url)
        existing = positions.get(key)
        if existing is not None:
            if enrich:
                prior_url, prior_title, prior_snippet, prior_engine = merged[existing]
                better_title = title if (looks_like_domain_only(prior_title) and title
                                         and not looks_like_domain_only(title)) else prior_title
                better_snippet = prior_snippet if len(prior_snippet) >= len(snippet) else snippet
                merged[existing] = (prior_url, better_title, better_snippet, prior_engine)
            return False
        positions[key] = len(merged)
        merged.append((url, title, snippet, engine))
        return len(merged) >= limit

    if grounded and grounded.ok:
        for candidate in grounded.candidates:
            url = (candidate.url or "").strip()
            if url and _add(url, (candidate.title or url).strip(), (candidate.snippet or "").strip(),
                            candidate.engine, enrich=False):
                return merged
    for result in (raw or {}).get("results") or []:
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        if not url:
            continue
        if _add(url, str(result.get("title") or url).strip(), str(result.get("content") or "").strip(),
                str(result.get("engine") or "searxng").strip(), enrich=True):
            break
    return merged


def fallback_results(candidates: list[Candidate], top_k: int) -> list[dict[str, Any]]:
    """Encode unranked candidates with raw snippets, deduplicated by URL up to ``top_k``."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for url, title, snippet, engine in candidates:
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(_encode_result(url, title, snippet, engine, ranked=False))
        if len(out) >= top_k:
            break
    return out


class Bridge:
    """Wiring of policy, keys, grounding, rerank and the RAG pipeline for one process."""

    def __init__(self, env: Mapping[str, str], *,
                 client_factory: Callable[[], httpx.AsyncClient] = lambda: httpx.AsyncClient(http2=False),
                 pipeline_options: Mapping[str, Any] | None = None) -> None:
        self.env = dict(env)
        self.config = BridgeConfig.from_env(self.env)
        self.client_factory = client_factory
        self.policy = PolicyStore(self.config.policy_file)
        self.keys = BridgeKeys(self.env)
        self.grounding = GroundingService(self.policy, self.keys, environ=self.env, client_factory=client_factory)
        self.reranker = RerankService(self.policy, self.keys, environ=self.env, client_factory=client_factory)
        self.pipeline = RagPipeline(RagSettings.from_env(self.env), self.policy, self.reranker, env=self.env,
                                    **dict(pipeline_options or {}))

    def _snapshot_state_sync(self) -> tuple[dict[str, Any], dict[str, Any], KeySnapshot]:
        policy_doc, policy_status = self.policy.snapshot()
        return policy_doc, policy_status, self.keys.snapshot()

    async def snapshot_state(self) -> tuple[dict[str, Any], dict[str, Any], KeySnapshot]:
        """Observe policy, policy status, and credentials once off the event loop."""
        return await asyncio.to_thread(self._snapshot_state_sync)

    async def upstream_search(self, query: str, pageno: int, language: str | None,
                              categories: str | None) -> dict[str, Any]:
        params: dict[str, Any] = {"q": query, "format": "json", "pageno": pageno}
        if language:
            params["language"] = language
        if categories:
            params["categories"] = categories
        async with self.client_factory() as client:
            response = await client.get(f"{self.config.searxng_upstream}/search", params=params, headers=_FORWARD,
                                        timeout=20.0)
        response.raise_for_status()
        return response.json()

    async def build_rag_results(
        self,
        query: str,
        candidates: list[Candidate],
        *,
        policy_doc: Mapping[str, Any] | None = None,
        key_snapshot: KeySnapshot | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch, chunk, embed, cosine-preselect, rerank and diversify candidate documents."""
        if not candidates:
            return []
        config = self.config
        if policy_doc is None or key_snapshot is None:
            snap_policy, _, snap_keys = await self.snapshot_state()
            policy_doc = snap_policy if policy_doc is None else policy_doc
            key_snapshot = snap_keys if key_snapshot is None else key_snapshot
        started = time.monotonic()
        fetched = await self.pipeline.fetch_many((url, title) for url, title, _, _ in candidates)
        by_url = {url: (title, markdown, kind) for url, title, markdown, kind in fetched}
        _LOG.info("fetched %d in %.1fs", len(fetched), time.monotonic() - started)
        documents: list[list[Chunk]] = []
        snippets: list[Chunk] = []
        engines: dict[str, str] = {}
        titles: dict[str, str] = {}
        for url, title, snippet, engine in candidates:
            engines[url] = engine
            _, markdown, _ = by_url.get(url, (title, "", "error"))
            titles[url] = enrich_title(title, markdown)
            if markdown.strip():
                chunks = self.pipeline.chunk_markdown(markdown, url, titles[url])
                if config.max_chunks_per_doc > 0:
                    chunks = chunks[:config.max_chunks_per_doc]
                if chunks:
                    documents.append(chunks)
            elif snippet:
                snippets.append(Chunk(text=snippet, source_url=url, source_title=titles[url], chunk_index=0))
        capped = interleave_cap(documents, config.max_total_chunks)
        total = sum(len(doc) for doc in documents)
        if len(capped) < total:
            _LOG.info("capping chunks (interleaved) %d -> %d", total, len(capped))
        pool = capped + snippets
        if not pool:
            return []
        started = time.monotonic()
        async with self.client_factory() as client:
            vectors, model = await self.pipeline.embed_texts(client, [query] + [chunk.text for chunk in pool],
                                                             policy_doc=policy_doc)
        _LOG.info("embedded %d via %s (chunks=%d, snippets=%d) in %.1fs", len(pool) + 1, model, len(capped),
                  len(snippets), time.monotonic() - started)
        for chunk, vector in zip(pool, vectors[1:]):
            chunk.embedding = vector
        started = time.monotonic()
        limit = int((policy_doc.get("rerank") or {}).get("max_candidates") or 25)
        candidates_pool = cosine_topk(vectors[0], pool, limit)
        reranked = await self.pipeline.rerank_chunks(query, candidates_pool, policy_doc=policy_doc,
                                                     key_snapshot=key_snapshot)
        top = diversify_by_source(reranked, config.max_chunks_per_source, config.top_k)
        _LOG.info("reranked %d -> diversified %d (<=%d/src) in %.1fs", len(candidates_pool), len(top),
                  config.max_chunks_per_source, time.monotonic() - started)
        return [
            _encode_result(
                chunk.source_url,
                titles.get(chunk.source_url, chunk.source_title),
                chunk.text,
                engines.get(chunk.source_url, "searxng"),
                ranked=True,
                chunk_index=chunk.chunk_index,
            )
            for chunk in top
        ]


def create_app(env: Mapping[str, str] | None = None, *,
               client_factory: Callable[[], httpx.AsyncClient] | None = None,
               pipeline_options: Mapping[str, Any] | None = None, run_sweeper: bool = True) -> FastAPI:
    """Build the bridge application from the legacy environment variables."""
    ensure_log_handler()
    bridge = Bridge(dict(os.environ if env is None else env),
                    client_factory=client_factory or (lambda: httpx.AsyncClient(http2=False)),
                    pipeline_options=pipeline_options)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(bridge.pipeline.ensure_cache_dirs)
        task = asyncio.create_task(bridge.pipeline.cache_sweeper()) if run_sweeper else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await asyncio.to_thread(bridge.pipeline.shutdown)

    app = FastAPI(title="searxng-rag bridge", lifespan=lifespan)
    app.state.bridge = bridge
    config = bridge.config

    @app.get("/search")
    async def search(request: Request) -> JSONResponse:
        query = (request.query_params.get("q") or "").strip()
        if not query:
            return JSONResponse({"query": "", "results": []})
        try:
            pageno = max(1, int(request.query_params.get("pageno") or "1"))
        except ValueError:
            pageno = 1
        language = request.query_params.get("language")
        categories = (request.query_params.get("categories") or "").strip() or None
        mode = (request.query_params.get("source") or "auto").strip().lower()
        mode = mode if mode in _SOURCE_MODES else "auto"
        if pageno > 1 or (categories and categories.lower() not in ("general", "it", "science")):
            mode = "searxng"
        started = time.monotonic()
        policy_doc, _, key_snapshot = await bridge.snapshot_state()
        run_grounding, run_searxng = mode != "searxng", mode in ("auto", "searxng")
        labels, jobs = [], []
        if run_grounding:
            labels.append("grounding")
            jobs.append(asyncio.wait_for(
                bridge.grounding.search(query, language=language, source_mode=mode,
                                        policy_doc=policy_doc, key_snapshot=key_snapshot),
                timeout=config.pipeline_timeout_s))
        if run_searxng:
            labels.append("searxng")
            jobs.append(asyncio.wait_for(bridge.upstream_search(query, pageno, language, categories),
                                         timeout=config.pipeline_timeout_s))
        grounded: GroundingResult | None = None
        raw: dict[str, Any] | None = None
        searxng_error: str | None = None
        for label, outcome in zip(labels, await asyncio.gather(*jobs, return_exceptions=True)):
            if label == "grounding":
                grounded = (GroundingResult(ok=False, tier="none", errors=[type(outcome).__name__])
                            if isinstance(outcome, BaseException) else outcome)
            elif isinstance(outcome, BaseException):
                searxng_error = f"{type(outcome).__name__}: {outcome}"
                _LOG.warning("upstream search failed: %s", type(outcome).__name__)
            else:
                raw = outcome
        grounding_ok = bool(grounded and grounded.ok and grounded.candidates)
        failure = {"tier": grounded.tier if grounded else "none", "errors": grounded.errors if grounded else []}
        if not grounding_ok and run_searxng and raw is None:
            return JSONResponse({"query": query, "results": [], "error": "upstream-failed", "grounding": failure},
                                status_code=502)
        if not grounding_ok and not run_searxng:
            return JSONResponse({"query": query, "results": [], "error": "grounding-failed", "grounding": failure},
                                status_code=502)
        candidates = merge_candidates(grounded, raw, config.fetch_top_n)
        try:
            results = await asyncio.wait_for(
                bridge.build_rag_results(query, candidates, policy_doc=policy_doc, key_snapshot=key_snapshot),
                timeout=config.pipeline_timeout_s)
        except TimeoutError:
            _LOG.warning("rag pipeline timeout")
            results = []
        except EmbeddingUnavailable as exc:
            _LOG.warning("rag pipeline skipped: %s", exc)
            results = []
        except Exception as exc:  # The bridge always degrades to unranked candidates rather than failing.
            _LOG.warning("rag pipeline error: %s", type(exc).__name__)
            results = []
        if not results:
            results = fallback_results(candidates, config.top_k)
        payload = {
            "query": query,
            "number_of_results": len(results),
            "results": results[:config.top_k],
            "grounding": {
                "tier": grounded.tier if grounded else "skipped",
                "model": grounded.model if grounded else "",
                "queries": grounded.queries if grounded else [],
                "urls_found": len(grounded.candidates) if grounded else 0,
                "errors": grounded.errors if grounded else [],
                "searxng_error": searxng_error,
            },
        }
        _LOG.info("tier=%s top=%d in %.1fs", payload["grounding"]["tier"], len(payload["results"]),
                  time.monotonic() - started)
        return JSONResponse(payload)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/search/status")
    async def search_status() -> dict[str, Any]:
        policy_doc, policy_status, key_snapshot = await bridge.snapshot_state()
        return {
            "status": "ok",
            "grounding": bridge.grounding.status(policy_doc=policy_doc, key_snapshot=key_snapshot),
            "reranker": bridge.reranker.status(policy_doc=policy_doc, key_snapshot=key_snapshot),
            "policy": policy_doc,
            "policy_status": policy_status,
            "searxng": {"upstream": config.searxng_upstream},
            "rag": {"top_k": config.top_k, "fetch_top_n": config.fetch_top_n},
        }

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"error": {"message": "invalid JSON body"}}, status_code=400)
        raw = payload.get("input") if isinstance(payload, dict) else None
        if raw is None:
            return JSONResponse({"error": {"message": "missing 'input'"}}, status_code=400)
        if isinstance(raw, str):
            inputs = [raw]
        elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
            inputs = raw
        else:
            return JSONResponse({"error": {"message": "'input' must be a string or array of strings"}}, status_code=400)
        if str(payload.get("backend") or "").strip().lower() == "local":
            return JSONResponse({"error": {"message": "local embedding backend has been removed; use online backend"}},
                                status_code=400)
        if not inputs:
            return JSONResponse({"object": "list", "data": [], "model": str(payload.get("model") or ""),
                                 "usage": {"prompt_tokens": 0, "total_tokens": 0}})
        try:
            policy_doc = await asyncio.to_thread(bridge.policy.get)
            async with bridge.client_factory() as client:
                vectors, model = await bridge.pipeline.embed_texts(client, inputs, policy_doc=policy_doc)
        except EmbeddingUnavailable as exc:
            _LOG.info("/v1/embeddings unavailable: %s", exc)
            return JSONResponse({"error": {"message": str(exc), "type": "embedding_unavailable"}}, status_code=503)
        except Exception as exc:
            _LOG.warning("/v1/embeddings failed: %s", type(exc).__name__)
            return JSONResponse({"error": {"message": f"{type(exc).__name__}"}}, status_code=502)
        # "model" names the model that produced the vectors; lexical vectors are also flagged in a header.
        headers = {"X-Embedding-Fallback": "lexical"} if model == LEXICAL_EMBED_MODEL else None
        data = [{"object": "embedding", "index": i, "embedding": [float(x) for x in vector.tolist()]}
                for i, vector in enumerate(vectors)]
        return JSONResponse({"object": "list", "data": data, "model": model,
                             "dim": int(vectors[0].shape[0]) if vectors else 0,
                             "usage": {"prompt_tokens": 0, "total_tokens": 0}}, headers=headers)

    @app.post("/v1/rerank")
    async def rerank(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"error": {"message": "invalid JSON body"}}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": {"message": "invalid JSON body"}}, status_code=400)
        query, docs = payload.get("query"), payload.get("documents")
        if not isinstance(query, str) or not query.strip():
            return JSONResponse({"error": {"message": "missing 'query'"}}, status_code=400)
        if not isinstance(docs, list) or not all(isinstance(doc, str) for doc in docs):
            return JSONResponse({"error": {"message": "'documents' must be an array of strings"}}, status_code=400)
        if not docs:
            return JSONResponse({"model": "google-listwise-reranker", "results": []})
        top_n = payload.get("top_n")
        top_n = min(top_n if isinstance(top_n, int) and top_n > 0 else len(docs), len(docs))
        policy_doc, _, key_snapshot = await bridge.snapshot_state()
        found = await bridge.reranker.rerank(query.strip(), docs[:50],
                                             tier_override=str(payload.get("tier") or "").strip() or None,
                                             model_override=str(payload.get("model") or "").strip() or None,
                                             policy_doc=policy_doc, key_snapshot=key_snapshot)
        scores = found.get("scores")
        model = f"google:{found.get('tier')}:{found.get('model')}" if found.get("model") else "google-listwise-reranker"
        if not scores or len(scores) != min(len(docs), 50):
            results = [{"index": i, "relevance_score": float(len(docs) - i)} for i in range(top_n)]
            return JSONResponse({"model": model, "results": results, "fallback": True,
                                 "errors": found.get("errors", [])})
        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:top_n]
        return JSONResponse({"model": model, "results": [{"index": i, "relevance_score": float(scores[i])}
                                                         for i in order],
                             "tier": found.get("tier"), "errors": found.get("errors", [])})

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        policy = await asyncio.to_thread(bridge.policy.get)
        embed = list(policy.get("embed", {}).get("online_models") or [])
        rerank_models = [model for tier in ("aistudio", "antigravity", "gcp")
                         for model in policy.get("rerank", {}).get(f"{tier}_models") or []]
        return {"object": "list", "data": [{"id": model, "object": "model", "owned_by": "searxng-rag"}
                                           for model in sorted(set(embed + rerank_models))]}

    @app.api_route("/{full_path:path}", methods=["GET", "POST"])
    async def passthrough(full_path: str, request: Request) -> Response:
        url = f"{config.searxng_upstream}/{full_path}"
        params = dict(request.query_params)
        headers = dict(_FORWARD)
        try:
            async with bridge.client_factory() as client:
                if request.method == "GET":
                    response = await client.get(url, params=params, headers=headers, timeout=20.0)
                else:
                    headers["content-type"] = request.headers.get("content-type", "")
                    response = await client.post(url, params=params, content=await request.body(), headers=headers,
                                                 timeout=20.0)
        except httpx.HTTPError as exc:
            return JSONResponse({"error": type(exc).__name__}, status_code=502)
        return Response(content=response.content, status_code=response.status_code,
                        headers={"content-type": response.headers.get("content-type", "application/octet-stream")})

    return app


def __getattr__(name: str) -> Any:
    # `uvicorn mpsearchrag.server:app` builds the application from the process environment on first access.
    if name == "app":
        value = create_app()
        globals()["app"] = value
        return value
    raise AttributeError(name)
