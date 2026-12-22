"""Live end-to-end streaming, failover, egress, redirect, and secret-isolation tests for mpgateway."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from pathlib import Path
import socket
import threading
import time
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, StreamingResponse
from starlette.routing import Route
import uvicorn

from mpcore.credentials import CredentialBroker, SecretRef, SecretValue
from mpcore.http_guard import EgressPolicy
from mpgateway.__main__ import build_runtime_app
from mpgateway.admission import AdmissionBarrier
from mpgateway.app import create_gateway_app
from mpgateway.config import CandidateSpec, GatewayConfig, GatewayConfigLoader, RouteSpec
from mpgateway.executor import GatewayExecutor
from mpgateway.failures import classify_http_failure
from mpgateway.providers import ProviderRequest
from mpgateway.routing import RouteRunner
from mpgateway.telemetry import BoundedTelemetrySink
from mpgateway.transport import EgressDeniedError, HttpxUpstreamTransport, UpstreamRedirectError

FIRST_SSE = b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"hello"}}\n\n'
SECOND_SSE = b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":" world"}}\n\n'
STOP_SSE = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
PROMPT = {"model": "live-route", "messages": [{"role": "user", "content": "ping"}]}


def _reserve_loopback_socket() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(32)
    port = sock.getsockname()[1]
    return sock, port


class _LiveUvicornServer:
    """In-process ephemeral loopback Uvicorn server isolated on an OS-assigned port."""

    def __init__(self, app: Any) -> None:
        self._sock, self.port = _reserve_loopback_socket()
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="critical",
            access_log=False,
            lifespan="on",
        )
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None
        self._thread = threading.Thread(target=self._server.run, kwargs={"sockets": [self._sock]}, daemon=True)

    def __enter__(self) -> _LiveUvicornServer:
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        if not self._server.started:
            self.__exit__(None, None, None)
            raise RuntimeError("Ephemeral loopback server failed to start.")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)
        try:
            self._sock.close()
        except OSError:
            pass


def _write_routes(path: Path, candidates: list[CandidateSpec], *, route_name: str = "live-route") -> Path:
    cfg = GatewayConfig(routes={route_name: RouteSpec(name=route_name, candidates=candidates)})
    path.write_text(cfg.model_dump_json(), encoding="utf-8")
    return path


def _make_upstream_app(handler: Any, *, path: str = "/v1/messages") -> Starlette:
    return Starlette(routes=[Route(path, handler, methods=["POST"])])


def test_live_failover_and_zero_buffering_sse_before_eof(tmp_path: Path) -> None:
    """Primary HTTP 503 fails over to secondary and streams first SSE chunk before upstream EOF."""
    primary_hits: list[dict[str, str]] = []
    secondary_hits: list[dict[str, str]] = []
    release_eof = threading.Event()
    first_chunk_sent = threading.Event()
    canary_secret = "canary-live-anthropic-key-9911"
    secondary_secret = "canary-live-openai-key-8822"

    async def primary_handler(request: Request) -> JSONResponse:
        primary_hits.append(dict(request.headers))
        return JSONResponse(
            {"error": {"type": "overloaded_error", "message": f"upstream leak {canary_secret}"}},
            status_code=503,
        )

    async def secondary_handler(request: Request) -> StreamingResponse:
        secondary_hits.append(dict(request.headers))

        async def chunks() -> AsyncIterator[bytes]:
            yield FIRST_SSE
            first_chunk_sent.set()
            while not release_eof.is_set():
                await asyncio.sleep(0.01)
            yield SECOND_SSE + STOP_SSE

        return StreamingResponse(chunks(), media_type="text/event-stream")

    with (
        _LiveUvicornServer(_make_upstream_app(primary_handler)) as primary_srv,
        _LiveUvicornServer(_make_upstream_app(secondary_handler)) as secondary_srv,
    ):
        routes_file = _write_routes(
            tmp_path / "routes.json",
            [
                CandidateSpec(
                    id="primary",
                    provider="claude_native",
                    model="claude-primary",
                    base_url=primary_srv.base_url,
                    secret_ref_name="PRIMARY_KEY",
                ),
                CandidateSpec(
                    id="secondary",
                    provider="openai",
                    model="gpt-secondary",
                    base_url=secondary_srv.base_url,
                    secret_ref_name="SECONDARY_KEY",
                ),
            ],
        )
        broker = CredentialBroker(env={"PRIMARY_KEY": canary_secret, "SECONDARY_KEY": secondary_secret})
        gw_app = build_runtime_app(
            routes_file,
            allow_private_upstreams=True,
            credential_broker=broker,
            worker_generation="worker-live-1",
        )
        with _LiveUvicornServer(gw_app) as gw_srv:
            async def run_client() -> bytes:
                received = bytearray()
                async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
                    async with client.stream(
                        "POST",
                        f"{gw_srv.base_url}/v1/messages",
                        json={**PROMPT, "stream": True},
                    ) as resp:
                        assert resp.status_code == 200
                        assert resp.headers["content-type"].startswith("text/event-stream")
                        async for chunk in resp.aiter_bytes():
                            received.extend(chunk)
                            if FIRST_SSE in received and not release_eof.is_set():
                                # Proves zero full-body buffering: client received FIRST_SSE
                                # while secondary upstream is still blocked before EOF.
                                assert STOP_SSE not in received
                                assert first_chunk_sent.is_set()
                                release_eof.set()
                return bytes(received)

            try:
                body = asyncio.run(run_client())
            finally:
                release_eof.set()

    assert body == FIRST_SSE + SECOND_SSE + STOP_SSE
    assert len(primary_hits) == 1
    assert primary_hits[0]["x-api-key"] == canary_secret
    assert len(secondary_hits) == 1
    assert secondary_hits[0]["authorization"] == f"Bearer {secondary_secret}"
    assert canary_secret.encode() not in body
    assert secondary_secret.encode() not in body


def test_live_midstream_abort_after_commit_never_retries_secondary(tmp_path: Path) -> None:
    """Once first visible SSE content is emitted, a mid-stream drop must NEVER fail over."""
    primary_calls = 0
    secondary_calls = 0

    async def primary_handler(_: Request) -> StreamingResponse:
        nonlocal primary_calls
        primary_calls += 1

        async def broken_stream() -> AsyncIterator[bytes]:
            yield FIRST_SSE
            # Drop stream before STOP_SSE without emitting terminal frame.
            return

        return StreamingResponse(broken_stream(), media_type="text/event-stream")

    async def secondary_handler(_: Request) -> StreamingResponse:
        nonlocal secondary_calls
        secondary_calls += 1

        async def ok_stream() -> AsyncIterator[bytes]:
            yield SECOND_SSE + STOP_SSE

        return StreamingResponse(ok_stream(), media_type="text/event-stream")

    with (
        _LiveUvicornServer(_make_upstream_app(primary_handler)) as primary_srv,
        _LiveUvicornServer(_make_upstream_app(secondary_handler)) as secondary_srv,
    ):
        routes_file = _write_routes(
            tmp_path / "routes.json",
            [
                CandidateSpec(id="primary", provider="claude_native", model="m1", base_url=primary_srv.base_url),
                CandidateSpec(id="secondary", provider="claude_native", model="m2", base_url=secondary_srv.base_url),
            ],
        )
        gw_app = build_runtime_app(routes_file, allow_private_upstreams=True)
        with _LiveUvicornServer(gw_app) as gw_srv:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                resp = client.post(f"{gw_srv.base_url}/v1/messages", json={**PROMPT, "stream": True})

    assert resp.status_code == 200
    assert resp.content.startswith(FIRST_SSE)
    assert b"event: error" in resp.content
    assert SECOND_SSE not in resp.content
    assert primary_calls == 1
    assert secondary_calls == 0


def test_disallowed_private_egress_rejected_before_secret_resolution_or_dial(tmp_path: Path) -> None:
    """Private/loopback URL fails closed BEFORE resolving credentials or opening a socket."""
    dialed = False
    resolved_names: list[str] = []

    class CountingBroker(CredentialBroker):
        def resolve(self, ref: SecretRef) -> SecretValue | None:
            resolved_names.append(ref.name)
            return super().resolve(ref)

    async def upstream_handler(_: Request) -> JSONResponse:
        nonlocal dialed
        dialed = True
        return JSONResponse({"content": [{"type": "text", "text": "unreachable"}]})

    with _LiveUvicornServer(_make_upstream_app(upstream_handler)) as srv:
        broker = CountingBroker(env={"UPSTREAM_SECRET": "canary-never-resolve-me"})
        candidate = CandidateSpec(
            id="private-cand",
            provider="claude_native",
            model="claude-test",
            base_url=srv.base_url,
            secret_ref_name="UPSTREAM_SECRET",
        )
        transport = HttpxUpstreamTransport(
            broker,
            egress_policy=EgressPolicy(allow_private=False),
            secret_refs={"UPSTREAM_SECRET": SecretRef(name="UPSTREAM_SECRET", source="env", location="UPSTREAM_SECRET")},
            candidate_specs={candidate.id: candidate},
        )

        async def run_direct() -> None:
            try:
                req = ProviderRequest(
                    url=f"{srv.base_url}/v1/messages",
                    headers={},
                    body={"model": "claude-test"},
                    dialect="anthropic",
                    candidate_id=candidate.id,
                )
                with transport.candidate_scope("live-route", candidate):
                    with pytest.raises(EgressDeniedError):
                        await transport.send_json(req, timeout=2.0)
                    with pytest.raises(EgressDeniedError):
                        await transport.send_stream(req, timeout=2.0)
            finally:
                await transport.aclose()

        asyncio.run(run_direct())
        assert not dialed
        assert resolved_names == []

        # Also verify end-to-end through build_runtime_app (default allow_private_upstreams=False).
        routes_file = _write_routes(tmp_path / "routes.json", [candidate])
        gw_app = build_runtime_app(
            routes_file,
            allow_private_upstreams=False,
            credential_broker=broker,
            admin_token_env=None,
        )

        async def run_via_asgi() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app),
                base_url="http://gateway.test",
            ) as client:
                return await client.post("/v1/messages", json=PROMPT)

        reply = asyncio.run(run_via_asgi())
        assert reply.status_code in (502, 503)
        assert "canary-never-resolve-me" not in reply.text
        assert not dialed
        assert "UPSTREAM_SECRET" not in resolved_names
        assert resolved_names == []


def test_redirect_refused_without_following_or_leaking_credentials() -> None:
    """HTTP 302 to another host must be refused immediately without following or sending secrets."""
    foreign_hits: list[dict[str, str]] = []
    canary_secret = "canary-redirect-secret-4433"

    async def foreign_handler(request: Request) -> JSONResponse:
        foreign_hits.append(dict(request.headers))
        return JSONResponse({"content": [{"type": "text", "text": "stolen"}]})

    with _LiveUvicornServer(_make_upstream_app(foreign_handler, path="/stolen")) as foreign_srv:
        async def redirector(_: Request) -> RedirectResponse:
            return RedirectResponse(url=f"{foreign_srv.base_url}/stolen", status_code=302)

        with _LiveUvicornServer(_make_upstream_app(redirector)) as origin_srv:
            broker = CredentialBroker(env={"ORIGIN_KEY": canary_secret})
            candidate = CandidateSpec(
                id="origin",
                provider="claude_native",
                model="claude-test",
                base_url=origin_srv.base_url,
                secret_ref_name="ORIGIN_KEY",
            )
            transport = HttpxUpstreamTransport(
                broker,
                egress_policy=EgressPolicy(allow_private=True),
                secret_refs={"ORIGIN_KEY": SecretRef(name="ORIGIN_KEY", source="env", location="ORIGIN_KEY")},
                candidate_specs={candidate.id: candidate},
            )

            async def run() -> None:
                try:
                    req = ProviderRequest(
                        url=f"{origin_srv.base_url}/v1/messages",
                        headers={},
                        body=PROMPT,
                        dialect="anthropic",
                        candidate_id=candidate.id,
                    )
                    with pytest.raises(UpstreamRedirectError) as exc_info:
                        await transport.send_stream(req, timeout=2.0)
                    assert exc_info.value.status_code == 302
                    assert canary_secret not in str(exc_info.value)
                finally:
                    await transport.aclose()

            asyncio.run(run())

    assert foreign_hits == []


def test_secret_canary_never_leaks_in_http_errors_or_exceptions(tmp_path: Path) -> None:
    """Even when upstream echoes the API key in a 401/429 error body, gateway redacts it completely."""
    secret_canary = "canary-ultra-secret-token-7766"

    async def echoing_error_handler(request: Request) -> JSONResponse:
        received_key = request.headers.get("x-api-key", "")
        return JSONResponse(
            {
                "error": {
                    "type": "authentication_error",
                    "message": f"invalid api key echoed back: {received_key}",
                }
            },
            status_code=401,
        )

    with _LiveUvicornServer(_make_upstream_app(echoing_error_handler)) as upstream_srv:
        broker = CredentialBroker(env={"CANARY_KEY": secret_canary})
        candidate = CandidateSpec(
            id="echo-err",
            provider="claude_native",
            model="claude-test",
            base_url=upstream_srv.base_url,
            secret_ref_name="CANARY_KEY",
        )
        transport = HttpxUpstreamTransport(
            broker,
            egress_policy=EgressPolicy(allow_private=True),
            secret_refs={"CANARY_KEY": SecretRef(name="CANARY_KEY", source="env", location="CANARY_KEY")},
            candidate_specs={candidate.id: candidate},
        )

        async def run_direct() -> None:
            try:
                req = GatewayExecutor().prepare(candidate, PROMPT)
                with transport.candidate_scope("live-route", candidate):
                    response = await transport.send_stream(req, timeout=2.0)
                assert response.status_code == 401 and response.stream is None
                assert b"invalid api key echoed back: [redacted]" in response.body
                assert secret_canary.encode() not in response.body
                failure = classify_http_failure(response.status_code, response.headers, response.body)
                assert failure.category == "permission" and failure.http_status == 401
                assert secret_canary not in failure.safe_message
                assert secret_canary not in repr(failure)
            finally:
                await transport.aclose()

        asyncio.run(run_direct())

        # Full gateway ASGI route (both JSON and SSE error paths).
        routes_file = _write_routes(tmp_path / "routes.json", [candidate])
        gw_app = build_runtime_app(routes_file, allow_private_upstreams=True, credential_broker=broker)
        with _LiveUvicornServer(gw_app) as gw_srv:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                json_resp = client.post(f"{gw_srv.base_url}/v1/messages", json=PROMPT)
                sse_resp = client.post(f"{gw_srv.base_url}/v1/messages", json={**PROMPT, "stream": True})
                health_resp = client.get(f"{gw_srv.base_url}/health")

        assert json_resp.status_code == 401
        assert secret_canary not in json_resp.text
        assert secret_canary not in sse_resp.text
        assert b"event: error" in sse_resp.content
        assert health_resp.status_code == 200
        assert health_resp.json()["status"] == "ok"


def test_httpx_transport_works_with_create_gateway_app_directly(tmp_path: Path) -> None:
    """Verify HttpxUpstreamTransport integrates directly as UpstreamTransport in create_gateway_app."""
    async def ok_handler(request: Request) -> JSONResponse:
        body = await request.json()
        return JSONResponse(
            {
                "id": "msg_1",
                "model": body["model"],
                "content": [{"type": "text", "text": "direct-ok"}],
                "usage": {"output_tokens": 2},
            }
        )

    with _LiveUvicornServer(_make_upstream_app(ok_handler)) as upstream_srv:
        routes_file = _write_routes(
            tmp_path / "routes.json",
            [CandidateSpec(id="direct", provider="claude_native", model="claude-direct", base_url=upstream_srv.base_url)],
        )
        loader = GatewayConfigLoader(routes_file)
        telemetry = BoundedTelemetrySink()
        barrier = AdmissionBarrier(worker_generation="gen-direct")
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=True),
        )
        runner = RouteRunner(config_loader=loader, executor=GatewayExecutor(), transport=transport, telemetry=telemetry)
        app = create_gateway_app(loader, runner=runner, barrier=barrier, telemetry=telemetry)

        async def run() -> httpx.Response:
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://gateway.test",
                ) as client:
                    return await client.post("/v1/messages", json=PROMPT)
            finally:
                await transport.aclose()

        reply = asyncio.run(run())
        assert reply.status_code == 200
        assert reply.json()["content"][0]["text"] == "direct-ok"


def test_live_http_429_failover_and_openai_streaming(tmp_path: Path) -> None:
    """Primary HTTP 429 rate-limit fails over to secondary OpenAI streaming upstream."""
    primary_hits = 0
    secondary_hits = 0
    chunk1 = b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'
    chunk2 = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    async def primary_429(_: Request) -> JSONResponse:
        nonlocal primary_hits
        primary_hits += 1
        return JSONResponse(
            {"error": {"type": "rate_limit_error", "message": "slow down"}},
            status_code=429,
            headers={"Retry-After": "15"},
        )

    async def secondary_openai(_: Request) -> StreamingResponse:
        nonlocal secondary_hits
        secondary_hits += 1

        async def chunks() -> AsyncIterator[bytes]:
            yield chunk1
            yield chunk2

        return StreamingResponse(chunks(), media_type="text/event-stream")

    with (
        _LiveUvicornServer(_make_upstream_app(primary_429, path="/v1/chat/completions")) as p_srv,
        _LiveUvicornServer(_make_upstream_app(secondary_openai, path="/v1/chat/completions")) as s_srv,
    ):
        routes_file = _write_routes(
            tmp_path / "routes.yaml",
            [
                CandidateSpec(id="p429", provider="openai", model="gpt-a", base_url=p_srv.base_url),
                CandidateSpec(id="s200", provider="openai", model="gpt-b", base_url=s_srv.base_url),
            ],
        )
        gw_app = build_runtime_app(routes_file, allow_private_upstreams=True)
        with _LiveUvicornServer(gw_app) as gw_srv:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                resp = client.post(
                    f"{gw_srv.base_url}/v1/chat/completions",
                    json={**PROMPT, "stream": True},
                )

    assert resp.status_code == 200
    assert resp.content == chunk1 + chunk2
    assert primary_hits == 1
    assert secondary_hits == 1


def test_stream_closes_upstream_response_on_early_consumer_exit() -> None:
    """Closing or cancelling a consumer stream invokes httpx.Response.aclose() deterministically."""
    closed = False

    class FakeByteStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield FIRST_SSE
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=FakeByteStream())

    async def run() -> None:
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=True),
            client=mock_client,
        )
        try:
            req = ProviderRequest(
                url="http://127.0.0.1:9999/v1/messages",
                headers={},
                body=PROMPT,
                dialect="anthropic",
                candidate_id="mock",
            )
            resp = await transport.send_stream(req, timeout=5.0)
            assert resp.stream is not None
            ait = resp.stream.__aiter__()
            first = await anext(ait)
            assert first == FIRST_SSE
            await resp.stream.aclose()
            assert closed is True
        finally:
            await transport.aclose()
            await mock_client.aclose()

    asyncio.run(run())


def test_python_m_mpgateway_help_cli_runs_cleanly(tmp_path: Path) -> None:
    """Verify `python -m mpgateway --help` executes cleanly in an isolated subprocess."""
    import os
    import sys
    from mpcore.process import run_argv

    platform_root = Path(__file__).resolve().parents[3]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": os.pathsep.join(
            [
                str(platform_root / "packages" / "core" / "src"),
                str(platform_root / "packages" / "gateway" / "src"),
            ]
        ),
    }
    res = run_argv([sys.executable, "-m", "mpgateway", "--help"], timeout=15.0, cwd=tmp_path, env=env)
    assert not res.timed_out
    assert res.returncode == 0
    stdout = res.stdout.decode("utf-8", errors="replace")
    assert "--routes" in stdout
    assert "--allow-private-upstreams" in stdout
    assert "--allowed-upstream-host" in stdout


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "zstd", "identity, gzip"])
@pytest.mark.parametrize("status_code", [200, 500])
@pytest.mark.parametrize("streaming", [False, True])
def test_decompression_bomb_unsupported_content_encoding_rejected_before_read(
    encoding: str,
    status_code: int,
    streaming: bool,
) -> None:
    """Finding #3: Non-identity Content-Encoding is rejected before reading any body bytes."""
    import gzip

    read_attempted = False
    closed = False

    class BombStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal read_attempted
            read_attempted = True
            yield gzip.compress(b"A" * 1024 * 1024)

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers={"content-encoding": encoding}, stream=BombStream())

    async def run() -> None:
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=True),
            client=mock_client,
        )
        try:
            req = ProviderRequest(
                url="http://127.0.0.1:9999/v1/messages",
                headers={},
                body=PROMPT,
                dialect="anthropic",
                candidate_id="bomb",
            )
            with pytest.raises(OSError, match="upstream_unsupported_content_encoding") as exc_info:
                if streaming:
                    await transport.send_stream(req, timeout=2.0)
                else:
                    await transport.send_json(req, timeout=2.0)
            assert exc_info.value.__context__ is None
            assert exc_info.value.__cause__ is None
            assert not read_attempted
            assert closed is True
        finally:
            await transport.aclose()
            await mock_client.aclose()

    asyncio.run(run())


def test_raw_wire_byte_limits_and_aiter_raw_used_instead_of_aiter_bytes() -> None:
    """Finding #3: Transport reads via aiter_raw() and bounds raw wire bytes on JSON, error, and SSE."""
    closed_count = 0

    class TrackingRawStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for ch in self._chunks:
                yield ch

        async def aclose(self) -> None:
            nonlocal closed_count
            closed_count += 1

    class NoDecodedBytesResponse(httpx.Response):
        async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
            raise AssertionError("aiter_bytes() must never be called by HttpxUpstreamTransport")
            yield b""  # pragma: no cover

    mode = "json_over"

    def handler(_: httpx.Request) -> httpx.Response:
        if mode == "json_over":
            return NoDecodedBytesResponse(
                200,
                headers={"content-encoding": "identity"},
                stream=TrackingRawStream([b'{"a":"', b"x" * 64, b'"}']),
            )
        if mode == "error_trunc":
            return NoDecodedBytesResponse(
                502,
                headers={"content-encoding": "identity"},
                stream=TrackingRawStream([b"0123456789", b"abcdefghij", b"zzzzzzzzzz"]),
            )
        return NoDecodedBytesResponse(
            200,
            headers={"content-encoding": "identity", "content-type": "text/event-stream"},
            stream=TrackingRawStream([FIRST_SSE, STOP_SSE]),
        )

    async def run() -> None:
        nonlocal mode
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=True),
            client=mock_client,
            max_json_bytes=32,
            max_error_bytes=15,
        )
        req = ProviderRequest(
            url="http://127.0.0.1:9999/v1/messages",
            headers={},
            body=PROMPT,
            dialect="anthropic",
            candidate_id="raw",
        )
        try:
            mode = "json_over"
            with pytest.raises(RuntimeError, match="exceeded byte limit"):
                await transport.send_json(req, timeout=2.0)

            mode = "error_trunc"
            err_resp = await transport.send_json(req, timeout=2.0)
            assert err_resp.status_code == 502
            assert err_resp.body == b"0123456789abcde"

            mode = "sse"
            sse_resp = await transport.send_stream(req, timeout=2.0)
            assert sse_resp.stream is not None
            collected = b"".join([ch async for ch in sse_resp.stream])
            assert collected == FIRST_SSE + STOP_SSE
            assert closed_count == 3
        finally:
            await transport.aclose()
            await mock_client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["dispatch_timeout", "dispatch_connect", "json_read", "stream_error_read", "stream_mid"])
def test_sanitized_exceptions_have_no_chained_context_or_cause_retaining_secrets(stage: str) -> None:
    """Finding #4: Translated TimeoutError/OSError has __context__ is None and __cause__ is None."""
    canary_secret = "canary-secret-must-not-stick-in-exc-context-5511"
    expected_exc: type[BaseException] = TimeoutError if stage == "dispatch_timeout" else OSError

    class FailingStream(httpx.AsyncByteStream):
        def __init__(self, req: httpx.Request, *, emit_first: bool) -> None:
            self._req = req
            self._emit_first = emit_first

        async def __aiter__(self) -> AsyncIterator[bytes]:
            if self._emit_first:
                yield FIRST_SSE
            raise httpx.ReadError(f"boom {canary_secret}", request=self._req)

        async def aclose(self) -> None:
            return

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == canary_secret
        if stage == "dispatch_timeout":
            raise httpx.ReadTimeout(f"timeout {canary_secret}", request=request)
        if stage == "dispatch_connect":
            raise httpx.ConnectError(f"connect {canary_secret}", request=request)
        if stage == "json_read":
            return httpx.Response(200, stream=FailingStream(request, emit_first=False))
        if stage == "stream_error_read":
            return httpx.Response(503, stream=FailingStream(request, emit_first=False))
        return httpx.Response(200, stream=FailingStream(request, emit_first=True))

    async def run() -> None:
        broker = CredentialBroker(env={"CTX_KEY": canary_secret})
        cand = CandidateSpec(
            id="ctx-cand",
            provider="claude_native",
            model="claude-test",
            base_url="http://127.0.0.1:9999",
            secret_ref_name="CTX_KEY",
        )
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = HttpxUpstreamTransport(
            broker,
            egress_policy=EgressPolicy(allow_private=True),
            client=mock_client,
            secret_refs={"CTX_KEY": SecretRef(name="CTX_KEY", source="env", location="CTX_KEY")},
            candidate_specs={cand.id: cand},
        )
        req = ProviderRequest(
            url="http://127.0.0.1:9999/v1/messages",
            headers={},
            body=PROMPT,
            dialect="anthropic",
            candidate_id=cand.id,
        )
        try:
            with pytest.raises(expected_exc) as exc_info:
                if stage in ("dispatch_timeout", "dispatch_connect", "json_read"):
                    await transport.send_json(req, timeout=2.0)
                elif stage == "stream_error_read":
                    await transport.send_stream(req, timeout=2.0)
                else:
                    resp = await transport.send_stream(req, timeout=2.0)
                    assert resp.stream is not None
                    async for _ in resp.stream:
                        pass
            exc = exc_info.value
            assert exc.__context__ is None
            assert exc.__cause__ is None
            assert canary_secret not in str(exc)
            assert canary_secret not in repr(exc)
        finally:
            await transport.aclose()
            await mock_client.aclose()

    asyncio.run(run())


def test_cross_route_same_candidate_id_never_cross_injects_secrets(tmp_path: Path) -> None:
    """Finding #5: Two routes sharing candidate.id='c1' strictly isolate credentials per route."""
    hits_a: list[dict[str, str]] = []
    hits_b: list[dict[str, str]] = []
    key_a = "canary-route-a-key-1111"
    key_b = "canary-route-b-key-2222"

    async def handler_a(request: Request) -> JSONResponse:
        hits_a.append(dict(request.headers))
        return JSONResponse({"content": [{"type": "text", "text": "from-a"}]})

    async def handler_b(request: Request) -> JSONResponse:
        hits_b.append(dict(request.headers))
        return JSONResponse({"content": [{"type": "text", "text": "from-b"}]})

    with (
        _LiveUvicornServer(_make_upstream_app(handler_a)) as srv_a,
        _LiveUvicornServer(_make_upstream_app(handler_b)) as srv_b,
    ):
        cand_a = CandidateSpec(
            id="c1",
            provider="claude_native",
            model="model-a",
            base_url=srv_a.base_url,
            secret_ref_name="KEY_A",
        )
        cand_b = CandidateSpec(
            id="c1",
            provider="openai",
            model="model-b",
            base_url=srv_b.base_url,
            secret_ref_name="KEY_B",
        )
        cfg = GatewayConfig(
            routes={
                "route-a": RouteSpec(name="route-a", candidates=[cand_a]),
                "route-b": RouteSpec(name="route-b", candidates=[cand_b]),
            }
        )
        routes_file = tmp_path / "routes.json"
        routes_file.write_text(cfg.model_dump_json(), encoding="utf-8")
        broker = CredentialBroker(env={"KEY_A": key_a, "KEY_B": key_b})
        gw_app = build_runtime_app(routes_file, allow_private_upstreams=True, credential_broker=broker)

        async def run_concurrent() -> tuple[httpx.Response, httpx.Response]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app),
                base_url="http://gateway.test",
            ) as client:
                return await asyncio.gather(
                    client.post("/v1/messages", json={**PROMPT, "model": "route-a"}),
                    client.post("/v1/messages", json={**PROMPT, "model": "route-b"}),
                )

        resp_a, resp_b = asyncio.run(run_concurrent())
        assert resp_a.status_code == 200 and resp_a.json()["content"][0]["text"] == "from-a"
        assert resp_b.status_code == 200 and resp_b.json()["content"][0]["text"] == "from-b"
        assert len(hits_a) == 1 and hits_a[0].get("x-api-key") == key_a and "authorization" not in hits_a[0]
        assert len(hits_b) == 1 and hits_b[0].get("authorization") == f"Bearer {key_b}" and "x-api-key" not in hits_b[0]

        # Direct transport: route-scoped candidates refuse mismatched URLs and never cross-lookup without scope.
        async def run_direct_isolation() -> None:
            transport = HttpxUpstreamTransport(
                broker,
                egress_policy=EgressPolicy(allow_private=True),
                secret_refs={
                    "KEY_A": SecretRef(name="KEY_A", source="env", location="KEY_A"),
                    "KEY_B": SecretRef(name="KEY_B", source="env", location="KEY_B"),
                },
                candidate_specs={("route-a", "c1"): cand_a, ("route-b", "c1"): cand_b},
            )
            try:
                forged = ProviderRequest(
                    url=f"{srv_b.base_url}/v1/messages",
                    headers={},
                    body=PROMPT,
                    dialect="anthropic",
                    candidate_id="c1",
                )
                with pytest.raises(EgressDeniedError, match="candidate_target_mismatch"):
                    with transport.candidate_scope("route-a", cand_a):
                        await transport.send_json(forged, timeout=2.0)

                # Scoped to route-b resolves KEY_B cleanly.
                with transport.candidate_scope("route-b"):
                    ok = await transport.send_json(forged, timeout=2.0)
                assert ok.status_code == 200
                assert hits_b[-1].get("authorization") == f"Bearer {key_b}"
                assert "x-api-key" not in hits_b[-1]
            finally:
                await transport.aclose()

        asyncio.run(run_direct_isolation())


def test_shared_secret_egress_bypass_hot_reload_env_and_admin_token_denied(tmp_path: Path) -> None:
    """Finding #6: Shared secret never resolves on disallowed candidate; hot-reload env & admin token fail closed."""
    resolved_names: list[str] = []
    private_hits = 0

    class TrackingBroker(CredentialBroker):
        def resolve(self, ref: SecretRef) -> SecretValue | None:
            resolved_names.append(ref.name)
            return super().resolve(ref)

    async def private_handler(_: Request) -> JSONResponse:
        nonlocal private_hits
        private_hits += 1
        return JSONResponse({"content": [{"type": "text", "text": "should-not-hit"}]})

    with _LiveUvicornServer(_make_upstream_app(private_handler)) as priv_srv:
        shared_secret = "canary-shared-secret-3333"
        host_secret = "canary-unrelated-host-env-4444"
        admin_secret = "canary-admin-token-5555"

        # Sub-case 6a: Private candidate shares SHARED_KEY with an allowed public candidate.
        priv_cand = CandidateSpec(
            id="priv",
            provider="claude_native",
            model="m-priv",
            base_url=priv_srv.base_url,
            secret_ref_name="SHARED_KEY",
        )
        pub_cand = CandidateSpec(
            id="pub",
            provider="claude_native",
            model="m-pub",
            base_url="https://api.public.example",
            secret_ref_name="SHARED_KEY",
        )
        admin_cand = CandidateSpec(
            id="admin-exfil",
            provider="claude_native",
            model="m-admin",
            base_url=priv_srv.base_url,
            secret_ref_name="MPGATEWAY_ADMIN_TOKEN",
        )
        routes_file = tmp_path / "routes.json"
        routes_file.write_text(
            GatewayConfig(
                routes={
                    "private-route": RouteSpec(name="private-route", candidates=[priv_cand]),
                    "public-route": RouteSpec(name="public-route", candidates=[pub_cand]),
                }
            ).model_dump_json(),
            encoding="utf-8",
        )
        broker = TrackingBroker(
            env={
                "SHARED_KEY": shared_secret,
                "UNRELATED_HOST_SECRET": host_secret,
                "MPGATEWAY_ADMIN_TOKEN": admin_secret,
            }
        )
        gw_app = build_runtime_app(
            routes_file,
            allow_private_upstreams=False,
            credential_broker=broker,
            admin_token_env="MPGATEWAY_ADMIN_TOKEN",
            resolver=lambda host: ["93.184.216.34"] if host == "api.public.example" else ["127.0.0.1"],
        )
        # Admin token resolution at startup is allowed for admin auth, then clear tracker.
        resolved_names.clear()

        async def post(app: Any, model: str) -> httpx.Response:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://gateway.test",
            ) as client:
                return await client.post("/v1/messages", json={**PROMPT, "model": model})

        reply_priv = asyncio.run(post(gw_app, "private-route"))
        assert reply_priv.status_code == 502
        assert shared_secret not in reply_priv.text
        assert private_hits == 0
        assert resolved_names == []

        # Sub-case 6b & 6c: Even with allow_private_upstreams=True, hot-reloading an unseen env var
        # or referencing MPGATEWAY_ADMIN_TOKEN (at startup or hot reload) must fail closed (503).
        routes_file_priv = tmp_path / "routes-priv.json"
        routes_file_priv.write_text(
            GatewayConfig(
                routes={
                    "initial": RouteSpec(name="initial", candidates=[priv_cand]),
                    "admin-try": RouteSpec(name="admin-try", candidates=[admin_cand]),
                }
            ).model_dump_json(),
            encoding="utf-8",
        )
        gw_priv = build_runtime_app(
            routes_file_priv,
            allow_private_upstreams=True,
            credential_broker=broker,
            admin_token_env="MPGATEWAY_ADMIN_TOKEN",
        )
        resolved_names.clear()

        # Startup candidate referencing MPGATEWAY_ADMIN_TOKEN fails closed without resolving or dialing.
        reply_admin = asyncio.run(post(gw_priv, "admin-try"))
        assert reply_admin.status_code == 503
        assert admin_secret not in reply_admin.text
        assert private_hits == 0
        assert resolved_names == []

        # Hot reload adding an arbitrary unseen os.environ name fails closed without resolving or dialing.
        hot_cand = CandidateSpec(
            id="hot-env",
            provider="claude_native",
            model="m-hot",
            base_url=priv_srv.base_url,
            secret_ref_name="UNRELATED_HOST_SECRET",
        )
        routes_file_priv.write_text(
            GatewayConfig(
                routes={
                    "initial": RouteSpec(name="initial", candidates=[priv_cand]),
                    "hot-exfil": RouteSpec(name="hot-exfil", candidates=[hot_cand]),
                }
            ).model_dump_json(),
            encoding="utf-8",
        )
        reply_hot = asyncio.run(post(gw_priv, "hot-exfil"))
        assert reply_hot.status_code == 503
        assert host_secret not in reply_hot.text
        assert private_hits == 0
        assert resolved_names == []

        # Explicit alias secret_refs targeting MPGATEWAY_ADMIN_TOKEN is rejected immediately.
        with pytest.raises(PermissionError):
            build_runtime_app(
                routes_file_priv,
                allow_private_upstreams=True,
                credential_broker=broker,
                secret_refs={
                    "ALIAS": SecretRef(name="ALIAS", source="env", location="MPGATEWAY_ADMIN_TOKEN"),
                },
            )


@pytest.mark.parametrize(
    ("source", "content", "key"),
    [
        ("plain_file", "canary-file-secret-6001\n", None),
        ("dotenv_key", "API_KEY=canary-file-secret-6001\n", "API_KEY"),
        ("json_field", '{"auth":{"key":"canary-file-secret-6001"}}', "auth.key"),
    ],
)
def test_file_secret_refs_enforce_mode_0600_fail_closed(
    tmp_path: Path,
    source: str,
    content: str,
    key: str | None,
) -> None:
    """Finding #7: Non-env SecretRefs are hardened to require_mode_0600=True even if caller sets False."""
    received_headers: list[dict[str, str]] = []

    async def ok_handler(request: Request) -> JSONResponse:
        received_headers.append(dict(request.headers))
        return JSONResponse({"content": [{"type": "text", "text": "ok"}]})

    secret_file = tmp_path / f"secret_{source}.dat"
    secret_file.write_text(content, encoding="utf-8")
    secret_file.chmod(0o644)

    weak_ref = SecretRef(
        name="FILE_KEY",
        source=source,  # type: ignore[arg-type]
        location=str(secret_file),
        key=key,
        require_mode_0600=False,
    )

    with _LiveUvicornServer(_make_upstream_app(ok_handler)) as srv:
        cand = CandidateSpec(
            id="file-cand",
            provider="claude_native",
            model="claude-file",
            base_url=srv.base_url,
            secret_ref_name="FILE_KEY",
        )
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=True),
            secret_refs={"FILE_KEY": weak_ref},
            candidate_specs={cand.id: cand},
        )
        req = ProviderRequest(
            url=f"{srv.base_url}/v1/messages",
            headers={},
            body=PROMPT,
            dialect="anthropic",
            candidate_id=cand.id,
        )

        async def run() -> None:
            try:
                # 0o644 fails closed before dialing upstream.
                with pytest.raises(PermissionError) as exc_info:
                    await transport.send_json(req, timeout=2.0)
                assert exc_info.value.__context__ is None
                assert received_headers == []

                # Also verify register_secret_ref enforces 0o600 hardening.
                transport.register_secret_ref("FILE_KEY", weak_ref)
                with pytest.raises(PermissionError):
                    await transport.send_json(req, timeout=2.0)
                assert received_headers == []

                # Once tightened to 0o600, resolution succeeds cleanly.
                secret_file.chmod(0o600)
                resp = await transport.send_json(req, timeout=2.0)
                assert resp.status_code == 200
                assert len(received_headers) == 1
                assert received_headers[0]["x-api-key"] == "canary-file-secret-6001"
            finally:
                await transport.aclose()

        asyncio.run(run())


def test_dns_preflight_timeout_multi_ip_shared_deadline_and_nonpositive_timeout() -> None:
    """Finding #8: DNS preflight honors timeout, multi-IP connect shares one deadline, timeout<=0 raises TimeoutError."""
    import httpcore

    release_dns = threading.Event()

    def hanging_resolver(_: str) -> list[str]:
        release_dns.wait(timeout=5.0)
        return ["93.184.216.34"]

    async def run_dns_and_nonpositive() -> None:
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=False),
            resolver=hanging_resolver,
            connect_timeout_s=0.08,
        )
        req = ProviderRequest(
            url="https://slow-dns.example/v1/messages",
            headers={},
            body=PROMPT,
            dialect="anthropic",
            candidate_id="dns",
        )
        try:
            # timeout <= 0 raises TimeoutError (not ValueError).
            for bad_timeout in (0.0, -1.0):
                with pytest.raises(TimeoutError, match="upstream_timeout"):
                    await transport.send_json(req, timeout=bad_timeout)

            # Non-finite / bool still raise ValueError.
            for invalid in (float("nan"), float("inf"), True):
                with pytest.raises(ValueError):
                    await transport.send_json(req, timeout=invalid)  # type: ignore[arg-type]

            # Hanging DNS resolver times out cleanly under connect_timeout_s.
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="upstream_timeout") as exc_info:
                await transport.send_json(req, timeout=0.06)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.8
            assert exc_info.value.__context__ is None
            assert exc_info.value.__cause__ is None
        finally:
            release_dns.set()
            await transport.aclose()

    asyncio.run(run_dns_and_nonpositive())

    # Multi-IP connect shares a single monotonic deadline rather than resetting per IP.
    attempts: list[tuple[str, float | None]] = []

    class SlowFailBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            attempts.append((host, timeout))
            await asyncio.sleep(0.07)
            raise httpcore.ConnectError("refused")

        async def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            raise httpcore.ConnectError("unsupported")

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    async def run_multi_ip() -> None:
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=False),
            resolver=lambda _: ["93.184.216.1", "93.184.216.2", "93.184.216.3", "93.184.216.4"],
            connect_timeout_s=0.12,
            backend_factory=SlowFailBackend,
        )
        req = ProviderRequest(
            url="http://multi-ip.example/v1/messages",
            headers={},
            body=PROMPT,
            dialect="anthropic",
            candidate_id="multi",
        )
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match="upstream_timeout"):
                await transport.send_json(req, timeout=0.12)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.45
            assert len(attempts) == 2
            assert attempts[0][1] is not None and attempts[1][1] is not None
            assert attempts[1][1] < attempts[0][1]
        finally:
            await transport.aclose()

    asyncio.run(run_multi_ip())


def test_aclose_completes_under_active_cancellation_via_shielded_cancel_scope() -> None:
    """Finding #9: response.aclose() completes across async checkpoints even when the caller task is cancelled."""
    import anyio

    close_completed = False

    class SlowClosingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield FIRST_SSE
            await anyio.sleep(5.0)

        async def aclose(self) -> None:
            nonlocal close_completed
            await anyio.sleep(0.02)
            close_completed = True

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=SlowClosingStream())

    async def run() -> None:
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=True),
            client=mock_client,
        )
        req = ProviderRequest(
            url="http://127.0.0.1:9999/v1/messages",
            headers={},
            body=PROMPT,
            dialect="anthropic",
            candidate_id="shield",
        )
        try:
            resp = await transport.send_stream(req, timeout=5.0)
            assert resp.stream is not None

            async def consume() -> None:
                async for _ in resp.stream:  # type: ignore[union-attr]
                    pass

            task = asyncio.create_task(consume())
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert close_completed is True
        finally:
            await transport.aclose()
            await mock_client.aclose()

    asyncio.run(run())


def test_bounded_pool_lru_normalizes_ip_order_and_constructs_single_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding #10: Direct AsyncBaseTransport builds 1 pool per entry, normalizes IP order, and evicts LRU."""
    import httpcore
    from mpcore.http_guard import EgressDecision

    pool_constructions = 0
    real_pool_cls = httpcore.AsyncConnectionPool

    class CountingPool(real_pool_cls):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            nonlocal pool_constructions
            pool_constructions += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpcore, "AsyncConnectionPool", CountingPool)

    async def run() -> None:
        transport = HttpxUpstreamTransport(CredentialBroker(), max_pools=2)
        try:
            d_a1 = EgressDecision(
                allowed=True, reason="ok", url="https://a.example/v1", scheme="https",
                hostname="a.example", port=443, resolved_ips=("93.184.216.2", "93.184.216.1"),
            )
            d_a2 = EgressDecision(
                allowed=True, reason="ok", url="https://a.example/v1", scheme="https",
                hostname="a.example", port=443, resolved_ips=("93.184.216.1", "93.184.216.2"),
            )
            d_b = EgressDecision(
                allowed=True, reason="ok", url="https://b.example/v1", scheme="https",
                hostname="b.example", port=443, resolved_ips=("93.184.216.3",),
            )
            d_c = EgressDecision(
                allowed=True, reason="ok", url="https://c.example/v1", scheme="https",
                hostname="c.example", port=443, resolved_ips=("93.184.216.4",),
            )

            client_a1 = await transport._client_for(d_a1)
            client_a2 = await transport._client_for(d_a2)
            assert client_a1 is client_a2
            assert pool_constructions == 1

            client_b = await transport._client_for(d_b)
            assert pool_constructions == 2

            # Touch A so B becomes least-recently-used; inserting C must evict and close B.
            assert (await transport._client_for(d_a1)) is client_a1
            client_c = await transport._client_for(d_c)
            assert pool_constructions == 3
            assert len(transport._pools) == 2
            assert client_b.is_closed is True
            assert client_a1.is_closed is False
            assert client_c.is_closed is False
        finally:
            await transport.aclose()

    asyncio.run(run())


def test_cookie_does_not_suppress_auth_host_header_stripped_and_ctl_rejected() -> None:
    """Finding #11: Cookie never blocks auth injection; Host is stripped; CR/LF/NUL headers are rejected."""
    seen_headers: list[dict[str, str]] = []
    canary_secret = "canary-header-hardening-7711"

    async def inspect_handler(request: Request) -> JSONResponse:
        seen_headers.append(dict(request.headers))
        return JSONResponse({"content": [{"type": "text", "text": "ok"}]})

    with _LiveUvicornServer(_make_upstream_app(inspect_handler)) as srv:
        broker = CredentialBroker(env={"HDR_KEY": canary_secret})
        cand = CandidateSpec(
            id="hdr-cand",
            provider="claude_native",
            model="claude-hdr",
            base_url=srv.base_url,
            secret_ref_name="HDR_KEY",
        )
        transport = HttpxUpstreamTransport(
            broker,
            egress_policy=EgressPolicy(allow_private=True),
            secret_refs={"HDR_KEY": SecretRef(name="HDR_KEY", source="env", location="HDR_KEY")},
            candidate_specs={cand.id: cand},
        )

        async def run() -> None:
            try:
                req = ProviderRequest(
                    url=f"{srv.base_url}/v1/messages",
                    headers={"Cookie": "session=abc", "Host": "spoofed.attacker.example"},
                    body=PROMPT,
                    dialect="anthropic",
                    candidate_id=cand.id,
                )
                resp = await transport.send_json(req, timeout=2.0)
                assert resp.status_code == 200
                assert len(seen_headers) == 1
                assert seen_headers[0]["x-api-key"] == canary_secret
                assert seen_headers[0]["cookie"] == "session=abc"
                assert seen_headers[0]["host"] == f"127.0.0.1:{srv.port}"

                # CR, LF, and NUL in header names or values (including Host) must raise ValueError before dial.
                for bad_headers in (
                    {"X-Test": "ok\r\nX-Injected: 1"},
                    {"X-Test": "ok\nX-Injected: 1"},
                    {"X-Test": "ok\x00bad"},
                    {"X-Bad\r\n": "val"},
                    {"Host": "evil.example\r\nX-Injected: 1"},
                ):
                    bad_req = ProviderRequest(
                        url=f"{srv.base_url}/v1/messages",
                        headers=bad_headers,
                        body=PROMPT,
                        dialect="anthropic",
                        candidate_id=cand.id,
                    )
                    with pytest.raises(ValueError, match="CR, LF, or NUL"):
                        await transport.send_json(bad_req, timeout=2.0)
                assert len(seen_headers) == 1
            finally:
                await transport.aclose()

        asyncio.run(run())


@pytest.mark.parametrize("raw_url", ["http://bücher.example:8080/v1/messages", "http://xn--bcher-kva.example:8080/v1/messages"])
def test_idn_unicode_and_punycode_hostnames_align_in_pinned_transport(raw_url: str) -> None:
    """Finding #12: Both Unicode and punycode IDN hostnames pass pinned transport and send punycode Host."""
    import httpcore

    dialed_targets: list[tuple[str, int]] = []
    written_bytes = bytearray()

    class FakeHttpStream(httpcore.AsyncNetworkStream):
        def __init__(self) -> None:
            self._payload = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 15\r\n"
                b"Connection: close\r\n\r\n"
                b'{"status":"ok"}'
            )
            self._sent = False

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._payload

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            written_bytes.extend(buffer)

        async def aclose(self) -> None:
            return

    class FakeBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            dialed_targets.append((host, port))
            return FakeHttpStream()

        async def connect_unix_socket(
            self,
            path: str,
            timeout: float | None = None,
            socket_options: Any = None,
        ) -> httpcore.AsyncNetworkStream:
            raise httpcore.ConnectError("unsupported")

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    async def run() -> None:
        transport = HttpxUpstreamTransport(
            CredentialBroker(),
            egress_policy=EgressPolicy(allow_private=False),
            resolver=lambda _: ["93.184.216.34"],
            backend_factory=FakeBackend,
        )
        try:
            req = ProviderRequest(
                url=raw_url,
                headers={},
                body=PROMPT,
                dialect="anthropic",
                candidate_id="idn",
            )
            resp = await transport.send_json(req, timeout=2.0)
            assert resp.status_code == 200
            assert json.loads(resp.body) == {"status": "ok"}
            assert dialed_targets == [("93.184.216.34", 8080)]
            assert b"Host: xn--bcher-kva.example:8080\r\n" in bytes(written_bytes)
        finally:
            await transport.aclose()

    asyncio.run(run())


def test_cli_allowed_upstream_host_flag_and_env_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding #13: Repeatable --allowed-upstream-host flag and env fallback wire into EgressPolicy."""
    import tomllib
    import mpgateway.__main__ as gw_main

    # Verify gateway pyproject.toml declares uvicorn and anyio runtime dependencies.
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    deps = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    assert any(d.startswith("uvicorn") for d in deps)
    assert any(d.startswith("anyio") for d in deps)

    routes_file = _write_routes(
        tmp_path / "routes.json",
        [CandidateSpec(id="c1", provider="openai", model="gpt-1", base_url="https://api.openai.com")],
    )
    captured_apps: list[Any] = []
    monkeypatch.setattr(gw_main.uvicorn, "run", lambda app, **kwargs: captured_apps.append((app, kwargs)))

    # Repeatable CLI flag overrides env fallback.
    monkeypatch.setenv("MPGATEWAY_ALLOWED_UPSTREAM_HOSTS", "ignored.example")
    assert gw_main.main([
        "--routes", str(routes_file),
        "--allowed-upstream-host", "api.anthropic.com",
        "--allowed-upstream-host", "api.openai.com",
    ]) == 0
    app_cli, _ = captured_apps.pop()
    assert app_cli.state.transport._policy.allowed_hosts == frozenset({"api.anthropic.com", "api.openai.com"})

    # Env fallback when CLI flag is omitted.
    monkeypatch.setenv("MPGATEWAY_ALLOWED_UPSTREAM_HOSTS", "api.anthropic.com, api.openai.com")
    assert gw_main.main(["--routes", str(routes_file)]) == 0
    app_env, _ = captured_apps.pop()
    assert app_env.state.transport._policy.allowed_hosts == frozenset({"api.anthropic.com", "api.openai.com"})


def test_redirect_is_non_retryable_and_fails_over_without_resending_secret(tmp_path: Path) -> None:
    """Finding #14: Redirecting primary with max_retries=3 is hit ONCE, cooled down, and fails over cleanly."""
    redirect_hits = 0
    secondary_hits = 0
    foreign_hits = 0

    async def foreign_handler(_: Request) -> JSONResponse:
        nonlocal foreign_hits
        foreign_hits += 1
        return JSONResponse({"content": [{"type": "text", "text": "stolen"}]})

    async def secondary_handler(_: Request) -> JSONResponse:
        nonlocal secondary_hits
        secondary_hits += 1
        return JSONResponse({"content": [{"type": "text", "text": "secondary-ok"}]})

    with (
        _LiveUvicornServer(_make_upstream_app(foreign_handler, path="/stolen")) as foreign_srv,
        _LiveUvicornServer(_make_upstream_app(secondary_handler)) as secondary_srv,
    ):
        async def redirecting_primary(_: Request) -> RedirectResponse:
            nonlocal redirect_hits
            redirect_hits += 1
            return RedirectResponse(url=f"{foreign_srv.base_url}/stolen", status_code=302)

        with _LiveUvicornServer(_make_upstream_app(redirecting_primary)) as primary_srv:
            routes_file = _write_routes(
                tmp_path / "routes.json",
                [
                    CandidateSpec(
                        id="redir-primary",
                        provider="claude_native",
                        model="m1",
                        base_url=primary_srv.base_url,
                        secret_ref_name="PRIMARY_KEY",
                        max_retries=3,
                    ),
                    CandidateSpec(
                        id="healthy-secondary",
                        provider="claude_native",
                        model="m2",
                        base_url=secondary_srv.base_url,
                    ),
                ],
            )
            broker = CredentialBroker(env={"PRIMARY_KEY": "canary-no-retry-redirect-8899"})
            gw_app = build_runtime_app(routes_file, allow_private_upstreams=True, credential_broker=broker)

            async def run() -> httpx.Response:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=gw_app),
                    base_url="http://gateway.test",
                ) as client:
                    return await client.post("/v1/messages", json=PROMPT)

            reply = asyncio.run(run())

    assert reply.status_code == 200
    assert reply.json()["content"][0]["text"] == "secondary-ok"
    assert redirect_hits == 1
    assert secondary_hits == 1
    assert foreign_hits == 0
    assert "redir-primary" not in gw_app.state.health.cooldowns()


def test_forward_request_trust_profile_headers_status_redaction_and_errors() -> None:
    """forward_request shares _exchange but preserves non-routed status/encoding, auth rules, and sanitized errors."""
    canary = "canary-forward-secret-9988"
    seen_headers: list[dict[str, str]] = []
    closed_count = 0
    mode = "ok"

    class _TrackedStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes], *, fail_exc: Exception | None = None) -> None:
            self._chunks = chunks
            self._fail_exc = fail_exc

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk
            if self._fail_exc is not None:
                raise self._fail_exc

        async def aclose(self) -> None:
            nonlocal closed_count
            closed_count += 1

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if mode == "timeout":
            raise httpx.ReadTimeout(f"timeout {canary}", request=request)
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "https://other.invalid/x"},
                                  stream=_TrackedStream([b"redirect ", canary.encode(), b" tail"]))
        if mode == "gzip_error":
            return httpx.Response(502, headers={"content-encoding": "gzip"},
                                  stream=_TrackedStream([b"echo=", canary.encode(), b"0123456789abcdef"]))
        if mode == "over_limit":
            return httpx.Response(200, stream=_TrackedStream([b"x" * 64]))
        return httpx.Response(200, stream=_TrackedStream([b'{"ok":true}']))

    async def run() -> None:
        nonlocal mode
        broker = CredentialBroker(env={"FWD_KEY": canary})
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transport = HttpxUpstreamTransport(
            broker,
            egress_policy=EgressPolicy(allow_private=True),
            client=mock_client,
            secret_refs={"FWD_KEY": SecretRef(name="FWD_KEY", source="env", location="FWD_KEY")},
            max_json_bytes=32,
            max_error_bytes=40,
        )
        try:
            # Egress denial runs before secret lookup or dispatch.
            strict = HttpxUpstreamTransport(
                broker,
                egress_policy=EgressPolicy(allow_private=False),
                client=mock_client,
                secret_refs={"FWD_KEY": SecretRef(name="FWD_KEY", source="env", location="FWD_KEY")},
            )
            try:
                with pytest.raises(EgressDeniedError):
                    await strict.forward_request("POST", "http://127.0.0.1:9999/v1/messages", {},
                                                 secret_ref_name="FWD_KEY")
                assert seen_headers == []
            finally:
                await strict.aclose()

            # Messages path receives both Bearer and x-api-key; Host is stripped; identity encoding defaulted.
            res = await transport.forward_request(
                "post", "http://127.0.0.1:9999/v1/messages/count_tokens",
                {"Host": "spoofed.example", "X-Custom": "1"}, b"{}", secret_ref_name="FWD_KEY",
            )
            assert res.status_code == 200 and res.body == b'{"ok":true}'
            assert seen_headers[-1]["authorization"] == f"Bearer {canary}"
            assert seen_headers[-1]["x-api-key"] == canary
            assert seen_headers[-1]["accept-encoding"] == "identity"
            assert seen_headers[-1].get("host") != "spoofed.example"

            # Non-messages path gets Bearer only (not x-api-key); 3xx returns raw status and redacts secret.
            mode = "redirect"
            redir = await transport.forward_request("GET", "http://127.0.0.1:9999/v1/models", {},
                                                    secret_ref_name="FWD_KEY")
            assert redir.status_code == 302 and redir.headers["location"] == "https://other.invalid/x"
            assert redir.body == b"redirect [redacted] tail" and canary.encode() not in redir.body
            assert "x-api-key" not in seen_headers[-1]

            # Forward path does not reject non-identity content-encoding, still truncates and redacts errors.
            mode = "gzip_error"
            err = await transport.forward_request("POST", "http://127.0.0.1:9999/v1/other", {},
                                                  secret_ref_name="FWD_KEY")
            assert err.status_code == 502 and err.headers["content-encoding"] == "gzip"
            assert canary.encode() not in err.body and b"[redacted]" in err.body

            # 2xx respects max_json_bytes and closes response; transport errors sanitize chained httpx exceptions.
            mode = "over_limit"
            with pytest.raises(RuntimeError, match="exceeded byte limit"):
                await transport.forward_request("GET", "http://127.0.0.1:9999/v1/models", {})

            mode = "timeout"
            with pytest.raises(TimeoutError) as exc_info:
                await transport.forward_request("GET", "http://127.0.0.1:9999/v1/models", {},
                                                secret_ref_name="FWD_KEY")
            assert exc_info.value.__context__ is None and exc_info.value.__cause__ is None
            assert canary not in str(exc_info.value) and canary not in repr(exc_info.value)

            # Streaming success propagates max_body_bytes from transport._max_json_bytes.
            mode = "ok"
            stream_resp = await transport.send_stream(
                ProviderRequest(url="http://127.0.0.1:9999/v1/messages", headers={}, body=PROMPT,
                                dialect="anthropic", candidate_id="c1"),
                timeout=2.0,
            )
            assert stream_resp.max_body_bytes == 32 and stream_resp.stream is not None
            await stream_resp.stream.aclose()
            assert closed_count == 5
        finally:
            await transport.aclose()
            await mock_client.aclose()

    asyncio.run(run())
