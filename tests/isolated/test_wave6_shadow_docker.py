"""Wave 6b real-Docker shadow stack: Frontdoor -> translating Gateway -> mock upstream, with PostgreSQL 16.

Skipped unless a Docker daemon answers. Every resource is ephemeral: unique names, a private bridge network,
no bind mounts (files are copied in with ``docker cp``), and a random loopback host port. Teardown runs in
``finally``. The test never talks to live services on :8850-:8860 or :9223.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pytest

_PLATFORM_ROOT = Path(__file__).resolve().parents[2]
_FRONTDOOR_CONTEXT = _PLATFORM_ROOT / "native" / "frontdoor"
_GATEWAY_DOCKERFILE = _PLATFORM_ROOT / "packages" / "gateway" / "Dockerfile"
_PG_IMAGE = "postgres:16-alpine"
# Test-only literals for a throwaway shadow network; never used outside this container set.
_KEY = "shadow-upstream-key-0001"
_PG_PASSWORD = "shadow-pg-password-0001"
_PG_DSN = f"postgresql://perfuser:{_PG_PASSWORD}@shadow-pg:5432/perfdb"
_ROUTES = """\
version: 1
routes:
  claude-default:
    name: claude-default
    candidates:
      - id: mock-anthropic
        provider: claude_native
        model: claude-shadow-test
        base_url: http://shadow-mock:9000
        secret_ref_name: SHADOW_UPSTREAM_KEY
  openai-compat:
    name: openai-compat
    candidates:
      - id: mock-openai
        provider: openai
        wire_dialect: openai_chat
        model: gpt-shadow-test
        base_url: http://shadow-mock:9000
        secret_ref_name: SHADOW_UPSTREAM_KEY
"""
_MOCK_UPSTREAM = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "__KEY__"


def sse(events):
    return "".join("event: " + name + "\ndata: " + json.dumps(data) + "\n\n" for name, data in events).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/v1/messages":
            if self.headers.get("x-api-key") != KEY:
                return self._send(401, b"{}", "application/json")
            if body.get("stream"):
                return self._send(200, sse([
                    ("message_start", {"type": "message_start", "message": {"id": "m1", "type": "message", "role": "assistant", "model": body.get("model"), "content": [], "stop_reason": None, "usage": {"input_tokens": 5, "output_tokens": 0}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "claude-sse-ok"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 7}}),
                    ("message_stop", {"type": "message_stop"}),
                ]), "text/event-stream")
            payload = {"id": "m2", "type": "message", "role": "assistant", "model": body.get("model"), "content": [{"type": "text", "text": "claude-json-ok"}], "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 4, "output_tokens": 6}}
            return self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
        if self.path == "/v1/chat/completions":
            if self.headers.get("authorization") != "Bearer " + KEY:
                return self._send(401, b"{}", "application/json")
            if body.get("stream"):
                chunks = [
                    {"id": "c1", "object": "chat.completion.chunk", "model": body.get("model"), "choices": [{"index": 0, "delta": {"role": "assistant", "content": "openai-"}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "model": body.get("model"), "choices": [{"index": 0, "delta": {"content": "sse-ok"}, "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "model": body.get("model"), "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}},
                ]
                raw = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
                return self._send(200, raw.encode("utf-8"), "text/event-stream")
            payload = {"id": "c2", "object": "chat.completion", "model": body.get("model"), "choices": [{"index": 0, "message": {"role": "assistant", "content": "openai-json-ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}
            return self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
        return self._send(404, b"{}", "application/json")


ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
'''


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=600)
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:2])} failed: {result.stderr.strip()[-800:]}")
    return result


def _free_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait(predicate, *, attempts: int = 80, delay: float = 0.25) -> bool:
    for _ in range(attempts):
        try:
            if predicate():
                return True
        except httpx.HTTPError:
            pass
        time.sleep(delay)
    return False


def _host_guard_enabled() -> bool:
    return os.environ.get("MP_TEST_HOST_GUARD", "on").lower() not in {"0", "off", "false", "no"}


@pytest.mark.skipif(
    _host_guard_enabled(),
    reason="Real-Docker shadow stack requires MP_TEST_HOST_GUARD=off (blocks mutating docker under default guard)",
)
@pytest.mark.skipif(not _docker_available(), reason="Docker daemon is not reachable")
def test_frontdoor_gateway_translation_and_perf_flush_against_postgres16(tmp_path: Path) -> None:
    run_id = uuid.uuid4().hex[:8]
    network = f"mp-wave6-net-{run_id}"
    containers = {role: f"mp-wave6-{role}-{run_id}" for role in ("pg", "mock", "gw", "fd")}
    images = {
        "frontdoor": f"macos-platform-test/frontdoor-shadow:{run_id}",
        "gateway": f"macos-platform-test/gateway-shadow:{run_id}",
    }
    fd_port = _free_loopback_port()
    host_files = tmp_path
    routes_path = host_files / "routes.yaml"
    routes_path.write_text(_ROUTES, encoding="utf-8")
    routes_path.chmod(0o644)
    mock_path = host_files / "mock_upstream.py"
    mock_path.write_text(_MOCK_UPSTREAM.replace("__KEY__", _KEY), encoding="utf-8")
    mock_path.chmod(0o644)
    created: list[str] = []
    try:
        _docker("build", "-q", "-t", images["frontdoor"], str(_FRONTDOOR_CONTEXT))
        _docker("build", "-q", "--build-arg", "INSTALL_EXTRAS=full", "-t", images["gateway"],
                "-f", str(_GATEWAY_DOCKERFILE), str(_PLATFORM_ROOT))
        _docker("network", "create", network)

        _docker("create", "--name", containers["pg"], "--network", network, "--network-alias", "shadow-pg",
                "-e", "POSTGRES_USER=perfuser", "-e", f"POSTGRES_PASSWORD={_PG_PASSWORD}", "-e", "POSTGRES_DB=perfdb",
                _PG_IMAGE)
        created.append(containers["pg"])
        _docker("start", containers["pg"])
        assert _wait(lambda: _docker("exec", containers["pg"], "pg_isready", "-U", "perfuser", "-d", "perfdb",
                                     check=False).returncode == 0), "PostgreSQL 16 never became ready"

        _docker("create", "--name", containers["mock"], "--network", network, "--network-alias", "shadow-mock",
                images["gateway"], "python3", "/tmp/mock_upstream.py")
        created.append(containers["mock"])
        _docker("cp", str(mock_path), f"{containers['mock']}:/tmp/mock_upstream.py")
        _docker("start", containers["mock"])

        _docker("create", "--name", containers["gw"], "--network", network, "--network-alias", "shadow-gw",
                "-e", f"SHADOW_UPSTREAM_KEY={_KEY}", "-e", f"SHADOW_PG_DSN={_PG_DSN}",
                images["gateway"], "python3", "-m", "mpgateway", "--routes", "/tmp/routes.yaml",
                "--host", "0.0.0.0", "--port", "8081", "--worker-generation", "shadow-gen-1",
                "--allow-private-upstreams", "--perf-pg-dsn-ref", "env:SHADOW_PG_DSN")
        created.append(containers["gw"])
        _docker("cp", str(routes_path), f"{containers['gw']}:/tmp/routes.yaml")
        _docker("start", containers["gw"])

        _docker("create", "--name", containers["fd"], "--network", network,
                "--tmpfs", "/run/frontdoor:rw,mode=0700,uid=65532,gid=65532",
                "-p", f"127.0.0.1:{fd_port}:8080", images["frontdoor"],
                "-listen=0.0.0.0:8080", "-target=http://shadow-gw:8081", "-worker-generation=shadow-gen-1",
                "-control-socket=/run/frontdoor/control.sock")
        created.append(containers["fd"])
        _docker("start", containers["fd"])

        base = f"http://127.0.0.1:{fd_port}"
        assert _wait(lambda: httpx.get(f"{base}/health", timeout=2.0).status_code == 200), "Frontdoor/worker not healthy"
        # The private admin surface must never be reachable through the public frontdoor.
        assert httpx.get(f"{base}/admin/status", timeout=5.0).status_code == 404

        def post(payload: dict) -> httpx.Response:
            return httpx.post(f"{base}/v1/messages", json=payload, timeout=20.0)

        def claude(stream: bool = False) -> dict:
            return {"model": "claude-default", "max_tokens": 32, "stream": stream,
                    "messages": [{"role": "user", "content": "hi"}]}

        def openai(stream: bool = False) -> dict:
            return {"model": "openai-compat", "max_tokens": 32, "stream": stream,
                    "messages": [{"role": "user", "content": "hi"}]}

        # Wait for the gateway worker to finish startup (unknown model returns 400 per legacy parity).
        assert _wait(lambda: post({"model": "missing-route", "max_tokens": 1, "messages": []}).status_code == 400), (
            "Gateway never became reachable behind Frontdoor"
        )

        # Passthrough route: gateway always streams upstream (to avoid 5-min read-idle drops) and
        # aggregates SSE back into Anthropic JSON for non-streaming clients, or relays SSE verbatim.
        claude_json = post(claude())
        assert claude_json.status_code == 200 and claude_json.headers["content-type"].startswith("application/json")
        assert claude_json.json()["content"][0]["text"] == "claude-sse-ok"
        with httpx.stream("POST", f"{base}/v1/messages", json=claude(stream=True), timeout=20.0) as sse:
            claude_sse = "".join(sse.iter_text())
        assert sse.status_code == 200 and "claude-sse-ok" in claude_sse and "message_stop" in claude_sse

        # Translating route: an Anthropic client reaches an OpenAI Chat upstream and gets Anthropic back.
        openai_json = post(openai())
        assert openai_json.status_code == 200, openai_json.text
        body = openai_json.json()
        assert body["type"] == "message" and body["content"][0]["text"] == "openai-sse-ok"
        assert body["stop_reason"] == "end_turn" and "choices" not in body
        with httpx.stream("POST", f"{base}/v1/messages", json=openai(stream=True), timeout=20.0) as sse:
            openai_sse = "".join(sse.iter_text())
        assert sse.status_code == 200
        text_deltas = [
            json.loads(line.removeprefix("data: "))["delta"]["text"]
            for line in openai_sse.splitlines()
            if line.startswith("data: ")
            and json.loads(line.removeprefix("data: ")).get("type") == "content_block_delta"
            and json.loads(line.removeprefix("data: ")).get("delta", {}).get("type") == "text_delta"
        ]
        assert "".join(text_deltas) == "openai-sse-ok", openai_sse
        assert "event: message_stop" in openai_sse
        assert "chat.completion.chunk" not in openai_sse, "raw OpenAI SSE leaked to the Anthropic client"

        # Graceful stop drives the lifespan flush of BoundedTelemetrySink into PostgreSQL 16.
        _docker("stop", "-t", "15", containers["gw"])
        rows = _docker("exec", containers["pg"], "psql", "-U", "perfuser", "-d", "perfdb", "-Atc",
                       "SELECT route, kind, status, count(*) FROM ucp_perf.records_v1 "
                       "GROUP BY 1,2,3 ORDER BY 1,2,3;").stdout.split()
        expected = {
            "claude-default|attempt|success|2",
            "claude-default|request|success|2",
            "openai-compat|attempt|success|2",
            "openai-compat|request|success|2",
        }
        assert expected <= set(rows), rows

        # The bearer key and the DSN password must never reach gateway logs.
        logs = _docker("logs", containers["gw"], check=False)
        combined = logs.stdout + logs.stderr
        assert _KEY not in combined and _PG_PASSWORD not in combined
    finally:
        for name in reversed(created):
            _docker("rm", "-f", name, check=False)
        _docker("network", "rm", network, check=False)
        for image in images.values():
            _docker("rmi", "-f", image, check=False)
        shutil.rmtree(host_files, ignore_errors=True)
