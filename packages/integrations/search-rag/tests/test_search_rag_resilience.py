"""Failure handling of the bridge: logging, malformed embedding bodies, stale vectors, threads and key reads."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np
import pytest

import mpcore
import mpsearchrag
from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.process import run_argv
from mpsearchrag.documents import LEXICAL_EMBED_MODEL, EmbeddingUnavailable, RagPipeline, RagSettings
from mpsearchrag.keys import BridgeKeys
from mpsearchrag.policy import PolicyStore
from mpsearchrag.rerank import RerankService

Responder = Callable[[httpx.Request, dict], httpx.Response]


class EmbedUpstream:
    """Bifrost /v1/embeddings stand-in: per-model responders, else unit vectors of `dim` dimensions."""

    def __init__(self, responders: dict[str, Responder] | None = None, dim: int = 3) -> None:
        self.responders = dict(responders or {})
        self.dim = dim
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.calls.append((payload["model"], payload["input"]))
        responder = self.responders.get(payload["model"])
        if responder is not None:
            return responder(request, payload)
        return httpx.Response(200, json={"data": [{"embedding": [1.0] * self.dim} for _ in payload["input"]]})

    def inputs_for(self, model: str) -> list[list[str]]:
        return [inputs for name, inputs in self.calls if name == model]


def make_pipeline(root: Path, policy_doc: dict, handler: Callable[[httpx.Request], httpx.Response] | None = None,
                  **settings: object) -> RagPipeline:
    root.mkdir(parents=True, exist_ok=True)
    policy_path = root / "policy.json"
    policy_path.write_text(json.dumps(policy_doc))
    policy = PolicyStore(policy_path)
    options: dict[str, object] = {"cache_dir": root / "cache", "ocr_enabled": False,
                                  "bifrost_base": "http://bifrost.test"}
    options.update(settings)
    transport = (lambda deadline: httpx.MockTransport(handler)) if handler is not None else None
    pipeline = RagPipeline(RagSettings(**options), policy, RerankService(policy, BridgeKeys({}), environ={}),
                           env={}, fetch_transport=transport)
    pipeline.ensure_cache_dirs()
    return pipeline


def run_embed(pipeline: RagPipeline, upstream: EmbedUpstream, texts: list[str]) -> tuple[list[np.ndarray], str]:
    async def go() -> tuple[list[np.ndarray], str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            return await pipeline.embed_texts(client, texts)

    return asyncio.run(go())


def embed_file(pipeline: RagPipeline, model: str, text: str) -> Path:
    return pipeline.embed_cache / f"{model}_{hashlib.sha1(text.encode()).hexdigest()}.npy"


# ----- logging under uvicorn ----------------------------------------------------------------------

_LOG_SCRIPT = """
import logging, sys
sys.path[:0] = sys.argv[2:]
if sys.argv[1] == "root-handler":
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="ROOT [%(name)s] %(message)s")
from uvicorn.config import Config
config = Config("mpsearchrag.server:app", host="127.0.0.1", port=8000)
config.load()
from mpsearchrag.server import create_app
create_app(run_sweeper=False)
logging.getLogger("mpsearchrag.server").info("bridge probe line")
logging.getLogger("mpsearchrag.documents").debug("bridge debug line")
"""


@pytest.mark.parametrize(("mode", "expected"), [
    ("uvicorn-default", "INFO [mpsearchrag.server] bridge probe line"),
    ("root-handler", "ROOT [mpsearchrag.server] bridge probe line"),
])
def test_bridge_info_lines_reach_stderr_exactly_once_under_uvicorn(tmp_path, mode, expected):
    # The app is loaded through uvicorn's own Config (its logging setup, then `module:app` import) and
    # built a second time; INFO lines must appear once, and an existing root handler must not be doubled.
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "CACHE_DIR": str(tmp_path / "cache"),
           "SEARXNG_RAG_POLICY_FILE": str(tmp_path / "absent.json"), "OCR_ENABLED": "0"}
    paths = [str(Path(mpsearchrag.__file__).parents[1]), str(Path(mpcore.__file__).parents[1])]
    result = run_argv([sys.executable, "-I", "-c", _LOG_SCRIPT, mode, *paths], env=env, cwd=tmp_path, timeout=60)
    stderr = result.stderr.decode()
    assert result.returncode == 0 and not result.timed_out, stderr
    assert stderr.count("bridge probe line") == 1 and expected in stderr, stderr
    assert "OCR disabled" in stderr and "bridge debug line" not in stderr


# ----- malformed embedding responses --------------------------------------------------------------

MALFORMED_BODIES = [
    pytest.param(b"<html>gateway error</html>", id="not-json"),
    pytest.param(b"[1, 2]", id="json-array"),
    pytest.param(b'"text"', id="json-string"),
    pytest.param(b"{}", id="missing-data"),
    pytest.param(b'{"data": 5}', id="data-not-list"),
    pytest.param(b'{"data": [{"vector": [1.0]}]}', id="missing-embedding"),
    pytest.param(b'{"data": [{"embedding": {"x": 1}}]}', id="embedding-object"),
    pytest.param(b'{"data": [{"embedding": ["a", "b"]}]}', id="embedding-strings"),
    pytest.param(b'{"data": [{"embedding": [[1.0, 2.0]]}]}', id="embedding-nested"),
    pytest.param(b'{"data": [{"embedding": []}]}', id="embedding-empty"),
]


@pytest.mark.parametrize("probe_sees_body", [False, True], ids=["embed-path", "probe-and-embed-path"])
@pytest.mark.parametrize("body", MALFORMED_BODIES)
def test_malformed_200_embedding_body_cools_the_model_and_falls_through(tmp_path, caplog, body, probe_sees_body):
    caplog.set_level(logging.INFO, logger="mpsearchrag")

    def malformed(request: httpx.Request, payload: dict) -> httpx.Response:
        if payload["input"] == ["ping"] and not probe_sees_body:
            return httpx.Response(200, json={"data": [{"embedding": [0.5, 0.5, 0.5]}]})
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    upstream = EmbedUpstream({"bad-model": malformed})
    pipeline = make_pipeline(tmp_path / "next", {"embed": {"online_models": ["bad-model", "good-model"]}})
    vectors, model = run_embed(pipeline, upstream, ["alpha"])
    assert model == "good-model" and [vector.shape for vector in vectors] == [(3,)]
    # The probe checks only the status, as before; the batch request judges the body and opens the breaker.
    assert upstream.inputs_for("bad-model") == [["ping"], ["alpha"]]
    assert not list(pipeline.embed_cache.glob("bad-model_*.npy"))
    assert "online embedding bad-model unavailable (RuntimeError" in caplog.text
    run_embed(pipeline, upstream, ["beta"])
    assert len(upstream.inputs_for("bad-model")) == 2  # Cooling: the model is skipped without a request.

    lexical = make_pipeline(tmp_path / "lexical", {"embed": {"online_models": ["bad-model"]}})
    vectors, model = run_embed(lexical, upstream, ["alpha"])
    assert model == LEXICAL_EMBED_MODEL and vectors[0].shape == (64,)


class _FailingBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise LookupError("unknown body encoding")
        yield b""  # pragma: no cover - makes this an async generator


@pytest.mark.parametrize(("probe_response", "reason"), [
    pytest.param(lambda: httpx.Response(200, content=b"\x00not-gzip", headers={"content-encoding": "gzip"}),
                 "probe failed (DecodingError)", id="undecodable-body"),
    pytest.param(lambda: httpx.Response(200, stream=_FailingBody()), "probe failed (LookupError)",
                 id="body-read-raises"),
    pytest.param(lambda: httpx.Response(503, text="down"), "probe failed (HTTP 503)", id="http-error"),
])
def test_failed_probe_cools_the_model_and_falls_back(tmp_path, probe_response, reason):
    def broken(request: httpx.Request, payload: dict) -> httpx.Response:
        return probe_response()

    upstream = EmbedUpstream({"bad-model": broken})
    pipeline = make_pipeline(tmp_path / "next", {"embed": {"online_models": ["bad-model", "good-model"]}})
    assert run_embed(pipeline, upstream, ["alpha", "beta"])[1] == "good-model"
    assert upstream.inputs_for("bad-model") == [["ping"]]  # No batch request after a failed probe.

    strict = make_pipeline(tmp_path / "strict",
                           {"embed": {"online_models": ["bad-model"], "fallback_lexical": False}})
    with pytest.raises(EmbeddingUnavailable, match=re.escape(f"bad-model: {reason}")):
        run_embed(strict, upstream, ["alpha"])
    lexical = make_pipeline(tmp_path / "lexical", {"embed": {"online_models": ["bad-model"]}})
    assert run_embed(lexical, upstream, ["alpha"])[1] == LEXICAL_EMBED_MODEL


# ----- stale vectors after a dimension change -----------------------------------------------------

def test_cached_vectors_of_a_stale_dimension_are_reembedded_not_mixed(tmp_path):
    upstream = EmbedUpstream(dim=3)
    pipeline = make_pipeline(tmp_path, {"embed": {"online_models": ["embed-1"]}})

    def seed(text: str, values: list[float]) -> None:
        np.save(embed_file(pipeline, "embed-1", text), np.asarray(values, dtype=np.float32))

    seed("old", [1.0, 2.0])
    embed_file(pipeline, "embed-1", "empty").write_bytes(b"")  # Unreadable entries count as missing.
    vectors, model = run_embed(pipeline, upstream, ["old", "new", "empty"])
    assert model == "embed-1" and [vector.shape for vector in vectors] == [(3,)] * 3
    assert upstream.inputs_for("embed-1") == [["ping"], ["new", "empty"], ["old"]]
    assert np.load(embed_file(pipeline, "embed-1", "old")).shape == (3,)  # The stale entry was replaced.

    seed("a", [1.0, 2.0])
    seed("b", [1.0, 2.0, 3.0])
    upstream.calls.clear()
    vectors, model = run_embed(pipeline, upstream, ["a", "b"])  # Fully cached but inconsistent.
    assert model == "embed-1" and [vector.shape for vector in vectors] == [(3,), (3,)]
    assert upstream.inputs_for("embed-1") == [["ping"], ["a", "b"]]

    upstream.calls.clear()
    assert run_embed(pipeline, upstream, ["a", "b"])[1] == "embed-1"
    assert upstream.calls == []  # A consistent cache is served without the upstream.


# ----- event loop and thread pools ----------------------------------------------------------------

def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_cache_reads_writes_and_fsync_run_off_the_event_loop(tmp_path, monkeypatch):
    seen: list[tuple[str, bool]] = []
    real_fsync, real_load = os.fsync, np.load

    def fsync(fd: int) -> None:
        seen.append(("fsync", _on_event_loop()))
        real_fsync(fd)

    def load(*args, **kwargs):
        seen.append(("np.load", _on_event_loop()))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(np, "load", load)
    pipeline = make_pipeline(tmp_path, {"embed": {"online_models": ["embed-1"]}},
                             handler=lambda request: httpx.Response(200, content=b"# Title\n\nbody text",
                                                                    headers={"content-type": "text/markdown"}))
    real_read = pipeline._read_cached

    def read_cached(*args, **kwargs):
        seen.append(("markdown read", _on_event_loop()))
        return real_read(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_read_cached", read_cached)

    async def go() -> tuple[tuple[str, str], tuple[str, str]]:
        first = await pipeline.fetch_and_parse("https://docs.example.org/a")
        second = await pipeline.fetch_and_parse("https://docs.example.org/a")
        async with httpx.AsyncClient(transport=httpx.MockTransport(EmbedUpstream())) as client:
            await pipeline.embed_texts(client, ["x", "y"])
            await pipeline.embed_texts(client, ["x", "y"])
        return first, second

    try:
        first, second = asyncio.run(go())
    finally:
        pipeline.shutdown()
    assert first[1] == "html" and second == first
    assert {kind for kind, _ in seen} == {"fsync", "np.load", "markdown read"}
    assert [kind for kind, on_loop in seen if on_loop] == []


def test_downloads_do_not_wait_behind_default_executor_work(tmp_path):
    pipeline = make_pipeline(tmp_path, {}, handler=lambda request: httpx.Response(
        200, content=b"page", headers={"content-type": "text/plain"}))

    async def go() -> tuple[int, bytes, str, str | None]:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        busy = loop.run_in_executor(None, release.wait, 10)  # A long conversion or OCR job.
        try:
            return await asyncio.wait_for(pipeline.fetch_body("https://docs.example.org/a", time.monotonic() + 5),
                                          timeout=2)
        finally:
            release.set()
            await busy

    try:
        status, body, _, _ = asyncio.run(go())
    finally:
        pipeline.shutdown()
    assert (status, body) == (200, b"page")


def test_cache_sweeper_survives_an_unexpected_error(tmp_path, monkeypatch, caplog):
    pipeline = make_pipeline(tmp_path, {}, sweep_interval_s=0.0)
    passes: list[int] = []
    second_pass = threading.Event()

    def flaky() -> tuple[int, int]:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("unexpected sweep fault")
        second_pass.set()
        return 0, 0

    monkeypatch.setattr(pipeline, "sweep_caches", flaky)

    async def go() -> tuple[bool, bool]:
        task = asyncio.create_task(pipeline.cache_sweeper())
        try:
            reached = await asyncio.to_thread(second_pass.wait, 2)
            return reached, not task.done()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    reached, alive = asyncio.run(go())
    assert reached and alive
    assert "cache sweep failed: RuntimeError: unexpected sweep fault" in caplog.text


# ----- CPA key projection -------------------------------------------------------------------------

class _ReplacingBroker(CredentialBroker):
    """Replace the projection right before each read, as a rotation racing the bridge would."""

    def __init__(self, path: Path, contents: list[str]) -> None:
        super().__init__(env={})
        self._path = path
        self._contents = list(contents)
        self.reads = 0

    def resolve(self, ref: SecretRef) -> SecretValue | None:
        if self._contents:
            self._path.write_text(self._contents.pop(0))
        self.reads += 1
        return super().resolve(ref)


def test_cpa_key_is_parsed_from_the_bytes_whose_newline_was_checked(tmp_path):
    projection = tmp_path / "cpa.env"
    projection.write_text("CPA_API_KEY=first\n")
    env = {"UCP_ENV_FILE": str(projection), "CPA_API_KEY": ""}
    racing = _ReplacingBroker(projection, ["CPA_API_KEY=tru", "CPA_API_KEY=second\n"])
    assert BridgeKeys(env, broker=racing).cpa_key() == "second" and racing.reads == 2
    steady = _ReplacingBroker(projection, [])
    assert BridgeKeys(env, broker=steady).cpa_key() == "second" and steady.reads == 1
    truncated = _ReplacingBroker(projection, ["CPA_API_KEY=tru", "CPA_API_KEY=trunc"])
    assert BridgeKeys(env, broker=truncated).cpa_key() == ""
    quoted = _ReplacingBroker(projection, ['CPA_API_KEY="quoted"\n'])
    assert BridgeKeys(env, broker=quoted).cpa_key() == "quoted"


# ----- single off-loop snapshot & tier attempt guarantees -----------------------------------------

def test_search_status_snapshots_policy_and_keys_once_off_event_loop(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from mpsearchrag.server import create_app

    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps({"grounding": {"aistudio_models": ["g1"]}, "rerank": {"aistudio_models": ["r1"]}}))
    a2a = tmp_path / "a2a.env"
    a2a.write_text("PROXY_API_KEY=proxy-key\n")
    cpa = tmp_path / "cpa.env"
    cpa.write_text("CPA_API_KEY=cpa-key\n")
    vk = tmp_path / "vk.json"
    vk.write_text('{"value": "vk-1"}')
    env = {
        "SEARXNG_RAG_POLICY_FILE": str(policy_path),
        "AISTUDIO_ENV_FILE": str(a2a),
        "CPA_API_KEY": "",
        "UCP_ENV_FILE": str(cpa),
        "VERTEX_VK_FILE": str(vk),
        "CACHE_DIR": str(tmp_path / "cache"),
        "OCR_ENABLED": "0",
    }
    app = create_app(env, run_sweeper=False)
    bridge = app.state.bridge

    calls: list[tuple[str, bool]] = []
    real_policy_snap = bridge.policy.snapshot
    real_aistudio = bridge.keys.aistudio_key
    real_cpa = bridge.keys.cpa_key
    real_vk = bridge.keys.vertex_vk

    def tracked_policy():
        calls.append(("policy", _on_event_loop()))
        return real_policy_snap()

    def tracked_aistudio():
        calls.append(("aistudio_key", _on_event_loop()))
        return real_aistudio()

    def tracked_cpa():
        calls.append(("cpa_key", _on_event_loop()))
        return real_cpa()

    def tracked_vk():
        calls.append(("vertex_vk", _on_event_loop()))
        return real_vk()

    monkeypatch.setattr(bridge.policy, "snapshot", tracked_policy)
    monkeypatch.setattr(bridge.keys, "aistudio_key", tracked_aistudio)
    monkeypatch.setattr(bridge.keys, "cpa_key", tracked_cpa)
    monkeypatch.setattr(bridge.keys, "vertex_vk", tracked_vk)

    with TestClient(app) as client:
        resp = client.get("/search/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["grounding"]["aistudio"]["has_key"] is True
    assert body["reranker"]["antigravity"]["has_key"] is True
    assert body["reranker"]["gcp"]["has_vk"] is True
    assert [name for name, _ in calls] == ["policy", "aistudio_key", "cpa_key", "vertex_vk"]
    assert [name for name, on_loop in calls if on_loop] == []


def test_grounding_cooling_models_do_not_spend_dispatch_cap(tmp_path):
    from mpsearchrag.grounding import GroundingService

    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps({
        "grounding": {
            "order": ["aistudio"],
            "aistudio_models": ["m1", "m2", "m3"],
            "aistudio_max_attempts": 1,
        }
    }))
    policy = PolicyStore(policy_path)
    dispatched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = request.url.path.split("/models/")[1].split(":")[0]
        dispatched.append(model)
        if model == "m2":
            return httpx.Response(200, json={"candidates": [{
                "content": {"parts": [{"text": "ok"}]},
                "groundingMetadata": {
                    "groundingChunks": [{"web": {"uri": "https://example.org/doc", "title": "Doc"}}],
                },
            }]})
        return httpx.Response(500, text="err")

    service = GroundingService(
        policy,
        BridgeKeys({"AISTUDIO_API_KEY": "k"}),
        environ={"AISTUDIO_BASE": "http://aistudio.test"},
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    service.ledger.record_failure("grounding-aistudio-model", "m1", reason="rate_429", ttl_seconds=60.0)
    result = asyncio.run(service.search("test query"))
    assert result.ok is True and result.model == "m2"
    assert dispatched == ["m2"]
    assert result.errors == ["m1:cooldown(rate_429)"]


def test_dataclass_env_binding_preserves_defaults_and_non_env_fields():
    from mpsearchrag.server import BridgeConfig

    rag = RagSettings.from_env({"HTML_READ_TTL_S": "1", "BIFROST_BASE": "http://b:8080/", "OCR_ENABLED": "0",
                                "FETCH_ALLOW_PRIVATE": "yes"})
    assert rag.html_read_ttl_s == 6 * 3600  # non-env field must not be exposed
    assert rag.bifrost_base == "http://b:8080"
    assert rag.ocr_enabled is False and rag.allow_private is True

    cfg = BridgeConfig.from_env({"SEARXNG_UPSTREAM": "http://s:8080/", "SEARXNG_RAG_POLICY_FILE": " /tmp/p.json "})
    assert cfg.searxng_upstream == "http://s:8080"
    assert cfg.policy_file == Path("/tmp/p.json")
    assert cfg.top_k == 6
