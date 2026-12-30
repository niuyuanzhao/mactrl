"""Real workspace HTTP and official Streamable HTTP MCP integration tests."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets

from mpcompute import ComputeBundle, ComputeSettings, default_compute_root
from mpcompute.mcp_server import INSTRUCTIONS, SERVER_NAME
from mpworkspace.app import close_workspace_app, create_workspace_app
from mpworkspace.config import WorkspaceConfig, hash_password
from mpworkspace.handler_base import BaseHandler

_API = "/api/compute"
_MCP = "/mcp/compute"
_PASSWORD = "isolated-test-password"
_REQUIRED_TOOLS = {
    "compute_status", "compute_eval", "compute_verify", "compute_matrix", "compute_sage", "compute_julia", "compute_octave",
    "lean_verify", "lean_goal", "library_search", "library_register", "library_call",
    "library_verify", "receipt_get", "compute_job_wait", "compute_job_status", "compute_jobs", "compute_job_cancel",
}


def _config(tmp_path: Path, **kwargs) -> WorkspaceConfig:
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    options = {"bundle_settings": {"compute": {"root": str(tmp_path / "compute")}}, **kwargs}
    return WorkspaceConfig(docs_root=docs, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache", **options)


@asynccontextmanager
async def _serve(tmp_path: Path, *, require_password: bool = False, proxy: bool = False):
    credentials = {}
    if require_password:
        salt, digest = hash_password(_PASSWORD)
        credentials = {"password_salt": salt, "password_hash": digest}
    config = _config(tmp_path, require_password=require_password, **credentials)
    bundle = ComputeBundle.from_workspace_config(config)
    try:
        app = create_workspace_app(config, bundles=[bundle])
    except BaseException:
        bundle.close()
        raise
    try:
        sockets = bind_sockets(0, address="127.0.0.1")
        server = HTTPServer(app, xheaders=proxy)
        server.add_sockets(sockets)
        url = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
        try:
            async with httpx.AsyncClient(base_url=url, timeout=40.0, trust_env=False) as client:
                yield client, url, bundle
        finally:
            server.stop()
            await server.close_all_connections()
    finally:
        worker = bundle.service._python._process
        await asyncio.to_thread(close_workspace_app, app)
        if worker is not None:
            assert worker.poll() is not None, f"Compute worker {worker.pid} was not reaped"


async def _post(client: httpx.AsyncClient, route: str, **body) -> dict:
    response = await client.post(f"{_API}/{route}", json=body)
    if response.status_code == 202:
        job_id = response.json()["job_id"]
        while True:
            waited = await client.post(f"{_API}/jobs/{job_id}/wait", json={"wait_s": 25})
            assert waited.status_code == 200, waited.text
            job = waited.json()["job"]
            if not job["running"]:
                assert job["result"] is not None, job
                return {**job["result"], "job_id": job_id, "job_status": job["job_status"], "running": False}
    assert response.status_code == 200, response.text
    return response.json()


def _without_job(payload: dict) -> dict:
    return {key: value for key, value in payload.items() if key not in {"job_id", "job_status", "running"}}


def _artifact() -> dict:
    return {
        "title": "Exact integer square",
        "code": "def run(n):\n    return n * n\n",
        "category": "algebra",
        "summary": "Square an integer exactly.",
        "math_spec": "n**2",
        "engine": "python",
        "assumptions": [{"name": "n", "domain": "integer"}],
        "cases": [{"inputs": {"n": 4}, "expected": 16}],
        "tags": ["exact"],
    }


def test_compute_bundle_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MP_COMPUTE_STATE_DIR", str(tmp_path / "default-compute"))
    assert ComputeSettings().root is None
    config = _config(tmp_path, bundle_settings={})
    bundle = ComputeBundle.from_workspace_config(config)
    try:
        assert bundle.name == "compute"
        assert bundle.service.library.root == default_compute_root().resolve()
        assert bundle.service.library.root not in (config.state_dir, config.cache_dir)
        assert bundle.service.lean._sandbox == (config.state_dir / "lean-sandbox").resolve()
    finally:
        bundle.close()
    explainer_sb = tmp_path / "custom-mathlib"
    config_inherit = _config(
        tmp_path,
        bundle_settings={"explainer": {"lean": {"sandbox_dir": str(explainer_sb), "executable": "/custom/lean"}}},
    )
    bundle_inherit = ComputeBundle.from_workspace_config(config_inherit)
    try:
        assert bundle_inherit.service.lean._sandbox == explainer_sb.resolve()
        assert bundle_inherit.service.lean._executable == "/custom/lean"
    finally:
        bundle_inherit.close()
    config = _config(tmp_path, bundle_settings={"compute": {"unknown": 1}})
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        ComputeBundle.from_workspace_config(config)


def test_compute_http_math_and_png(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "matplotlib"))

    async def exercise() -> None:
        async with _serve(tmp_path) as (client, _, bundle):
            status = (await client.get(f"{_API}/status")).json()
            assert status["ok"] and status["python"]["available"]
            assert status["library"]["artifact_count"] == 0
            assert bundle.service._python._process is None

            root_check = await _post(client, "inspect", expr="sqrt(x**2)")
            assert root_check["ok"] and root_check["latex"]
            assert any(note["code"] == "branch_cut_assumption" for note in root_check["diagnostics"])
            exp_check = await _post(client, "inspect", expr="exp(A+B)", rhs="exp(A)*exp(B)")
            assert exp_check["ok"] and exp_check["latex"]
            assert any(note["code"] == "noncommutative_ambiguity" for note in exp_check["diagnostics"])

            claim = {"lhs": "sqrt(x**2)", "rhs": "x"}
            refutation = await _post(client, "verify", **claim)
            assert refutation["agreement"] == "refuted"
            assert refutation["counterexamples"][0]["assignment"] == {"x": "-2"}
            agreement = await _post(client, "verify", **claim, assumptions=[{"name": "x", "domain": "positive"}])
            assert agreement["agreement"] == "agreed" and agreement["counterexamples"] == []

            matrix = await _post(client, "matrix", matrix=[[1, 2], [2, 1]])
            assert matrix["ok"] and matrix["agreement"] == "agreed" and matrix["receipt_id"]

            # The blank figure is a binary transport fixture, not a data visualization.
            code = "import matplotlib.pyplot as plt\nplt.figure()\nresult = inputs['n'] ** 2"
            output = await _post(client, "eval", code=code, inputs={"n": 3})
            assert output["ok"] and output["normalized"] == "9", output
            [artifact] = map(Path, output["artifacts"])
            [artifact_url] = output["artifact_urls"]
            assert artifact.parent == bundle.service.outputs_dir
            assert artifact_url == f"{_API}/output/{artifact.name}"
            png = await client.get(artifact_url)
            assert png.status_code == 200 and png.headers["content-type"] == "image/png"
            assert png.content.startswith(b"\x89PNG\r\n\x1a\n")
            assert png.content == artifact.read_bytes()
            no_output = await _post(client, "eval", code=code, inputs={"n": 3}, save_plots=False)
            assert no_output["ok"] and no_output["artifacts"] == no_output["artifact_urls"] == []

            outside = artifact.parent.parent / "outside.png"
            outside.write_bytes(png.content)
            (artifact.parent / "link.png").symlink_to(outside)
            (artifact.parent / "inside-link.png").symlink_to(artifact.name)
            (artifact.parent / "fake.png").write_text("not a PNG", encoding="utf-8")
            for name in ("%2e%2e%2foutside.png", "link.png", "inside-link.png", "fake.png", "missing.png", "invalid.txt"):
                rejected = await client.get(f"{_API}/output/{name}")
                assert rejected.status_code in (400, 404), (name, rejected.text)
                assert not rejected.json()["ok"]
            relocated = artifact.parent.rename(artifact.parent.parent / "relocated")
            artifact.parent.symlink_to(relocated, target_is_directory=True)
            assert (await client.get(artifact_url)).status_code in (400, 404)

    asyncio.run(exercise())


def test_compute_http_library_and_receipts(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (client, _, _):
            spec = _artifact()
            invalid = await _post(client, "library/register", id="bad-square", **{**spec, "code": "def run(n): return n"})
            assert not invalid["registered"] and not invalid["verification"]["passed"]
            registered = await _post(client, "library/register", id="exact-square", **spec)
            assert registered["registered"] and registered["verification"]["passed"]
            duplicate = await client.post(f"{_API}/library/register", json={**spec, "id": "exact-square", "overwrite": False})
            assert duplicate.status_code == 409 and not duplicate.json()["ok"]
            search = (await client.get(f"{_API}/library", params={
                "q": "square", "category": "algebra", "engine": "python", "tag": "exact", "limit": 1,
            })).json()
            assert search["count"] == 1 and search["artifacts"][0]["id"] == "exact-square"
            info = (await client.get(f"{_API}/library/exact-square")).json()
            assert info["spec"]["code"] == spec["code"] and info["verification_history"][0]["passed"]
            assert (await client.get(f"{_API}/library/call")).status_code == 404
            denied = await client.post(f"{_API}/library/exact-square", json={})
            assert (denied.status_code, denied.headers["Allow"], denied.json()) == (
                405, "GET", {"ok": False, "error": "Method not allowed"},
            )
            called = await _post(client, "library/call", artifact_id="exact-square", inputs={"n": 5})
            assert called["ok"] and called["normalized"] == "25"
            receipt_id = called["receipt_id"]
            recheck = await _post(client, "library/verify", artifact_id="exact-square")
            assert recheck["ok"] and recheck["checked"] == 1

            await _post(client, "eval", code="result = 42")
            receipt = (await client.get(f"{_API}/receipts/{receipt_id}")).json()
            assert receipt["ok"] and receipt["receipt"]["result"] == _without_job(called)
            listing = (await client.get(f"{_API}/receipts", params={
                "kind": "library_call", "artifact_id": "exact-square", "limit": 1,
            })).json()
            assert listing == {"ok": True, "receipts": [receipt["receipt"]]}
            latest = (await client.get(f"{_API}/receipts", params={"limit": 1})).json()
            assert latest["receipts"][0]["kind"] == "eval"
            for resource in ("library/bad-square", "receipts/rcpt_missing"):
                missing = await client.get(f"{_API}/{resource}")
                assert missing.status_code == 404 and not missing.json()["ok"]

    asyncio.run(exercise())


def test_compute_http_rejects_invalid_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (client, _, bundle):
            invalid_bodies = {
                "inspect": b'{"expr":"x", "extra":false}',
                "eval": b'{"code":"result = 2", "inputs":{"x":1e999}}',
                "verify": b'{"lhs":"x", "rhs":"x", "assumptions":[{"name":"x", "domain":"invalid"}]}',
                "matrix": b'{"matrix":[[true]]}',
                "sage": b'{"code":"2", "preparse":"false"}',
                "lean/verify": b'{"code":"", "timeout_s":NaN}',
                "lean/goal": b'{"code":"", "line":-1, "character":0}',
                "library/register": b'{"id":"/invalid", "title":"x", "code":"42"}',
                "library/call": b'{"artifact_id":"abc", "inputs":[1]}',
                "library/verify": b'[]',
            }
            for route, body in invalid_bodies.items():
                response = await client.post(f"{_API}/{route}", content=body)
                assert response.status_code == 400, (route, response.text)
                assert response.json()["ok"] is False and response.json()["error"]
            for body in (b"{", br'{"expr":"\ud800"}', '{"expr":"x","\u53d8\u91cf":1}'.encode()):
                malformed = await client.post(f"{_API}/inspect", content=body)
                assert malformed.status_code == 400 and not malformed.json()["ok"]
            for route in ("library", "receipts"):
                response = await client.get(f"{_API}/{route}", params={"limit": "not-an-int"})
                assert response.status_code == 400 and not response.json()["ok"]
            monkeypatch.setattr(BaseHandler, "_body_limit", 16)
            oversized = await client.post(f"{_API}/eval", json={"code": "result = 42"})
            assert oversized.status_code == 413 and oversized.json()["ok"] is False
            assert bundle.service._python._process is None

    asyncio.run(exercise())


def test_compute_real_streamable_http_mcp_client(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (http, url, _):
            via_json = await _post(http, "library/register", id="json-square", **_artifact())
            assert via_json["registered"]
            async with streamable_http_client(url + _MCP) as streams:
                # SDK 2.x yields two streams; the legacy client also yielded a session getter.
                async with ClientSession(*streams[:2]) as session:
                    init = await session.initialize()
                    assert init.server_info.name == SERVER_NAME and init.server_info.version == "0.2.0"
                    assert init.instructions == INSTRUCTIONS and init.capabilities.tools.list_changed is False
                    tools = (await session.list_tools()).tools
                    assert len(tools) == len(_REQUIRED_TOOLS) and {tool.name for tool in tools} == _REQUIRED_TOOLS
                    assert next(tool for tool in tools if tool.name == "compute_verify").input_schema["required"] == ["lhs", "rhs"]

                    async def call(name: str, **arguments) -> dict:
                        result = await session.call_tool(name, arguments)
                        assert not result.is_error and result.structured_content is not None, result
                        return result.structured_content

                    verified = await call("compute_verify", lhs="sqrt(x**2)", rhs="x")
                    assert verified["agreement"] == "refuted"
                    receipt = await call("receipt_get", receipt_id=verified["receipt_id"])
                    assert receipt["ok"] and receipt["receipt"]["result"] == _without_job(verified)
                    assert (await http.get(f"{_API}/receipts/{verified['receipt_id']}")).json() == receipt

                    registered = await call("library_register", artifact_id="mcp-square", **_artifact())
                    assert registered["registered"] and registered["verification"]["passed"]
                    for name in ("json-square", "mcp-square"):
                        called = await call("library_call", artifact_id=name, inputs={"n": 6})
                        assert called["ok"] and called["normalized"] == "36"
                        observed = (await http.get(f"{_API}/library/{name}")).json()
                        assert observed["spec"]["id"] == name
                    for name, args in (("unknown_tool", {}), ("compute_verify", {})):
                        error = await session.call_tool(name, args)
                        assert error.is_error and error.content

    asyncio.run(asyncio.wait_for(exercise(), timeout=60.0))


def test_compute_mcp_wire_protocol(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (http, _, _):
            async def rpc(method, request_id="test", **params):
                return await http.post(_MCP + "/", json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})

            for version, expected in (
                ("2024-11-05", "2024-11-05"), ("2025-03-26", "2025-03-26"),
                ("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"),
                ("2099-01-01", "2025-03-26"),
            ):
                init = await rpc("initialize", protocolVersion=version)
                assert init.status_code == 200
                assert init.headers["content-type"] == "application/json; charset=utf-8"
                assert "mcp-session-id" not in init.headers
                assert init.json()["result"]["protocolVersion"] == expected
            assert (await rpc("ping", request_id=0)).json() == {"jsonrpc": "2.0", "id": 0, "result": {}}
            assert (await rpc("unknown")).json()["error"]["code"] == -32601
            assert (await rpc("tools/call", name="compute_eval", arguments=[])).json()["error"]["code"] == -32602
            ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            bad_version = await http.post(_MCP, json=ping, headers={"MCP-Protocol-Version": "2099-01-01"})
            assert bad_version.status_code == 400 and bad_version.json()["error"]["code"] == -32600
            sse_only = await http.post(_MCP, json=ping, headers={"Accept": "text/event-stream"})
            assert sse_only.status_code == 406 and sse_only.json()["error"]["code"] == -32600

            for body, code in ((b"{", -32700), (b"[]", -32600), (b'{"id":7}', -32600)):
                error = await http.post(_MCP, content=body, headers={"Content-Type": "application/json"})
                assert error.status_code == 400 and error.json()["error"]["code"] == code
                assert error.json()["id"] is None
            not_json = await http.post(_MCP, content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}))
            assert not_json.status_code == 400 and not_json.json()["error"]["code"] == -32600
            for method in ("notifications/initialized", "notifications/cancelled"):
                notification = await http.post(_MCP, json={"jsonrpc": "2.0", "method": method})
                assert notification.status_code == 202 and notification.content == b""
            get = await http.get(_MCP, headers={"Accept": "text/event-stream"})
            assert get.status_code == 405 and get.headers["allow"] == "POST, DELETE"
            delete = await http.delete(_MCP)
            assert delete.status_code == 204 and delete.content == b""

    asyncio.run(exercise())


@pytest.mark.parametrize("require_password", [False, True])
def test_compute_inherits_workspace_auth(tmp_path: Path, require_password: bool) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path, require_password=require_password, proxy=True) as (http, _, bundle):
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            # A real listener interprets X-Real-IP as supplied by a trusted local proxy.
            for headers in ({"X-Real-IP": "192.0.2.100"}, *([{}] if require_password else [])):
                probes = [
                    await http.get(f"{_API}/status", headers=headers),
                    await http.post(f"{_API}/eval", json={"code": "result = 1"}, headers=headers),
                    await http.post(_MCP, json=rpc, headers=headers),
                    await http.get(_MCP, headers=headers),
                    await http.delete(_MCP, headers=headers),
                ]
                assert all(reply.status_code == 401 and "Basic" in reply.headers["www-authenticate"] for reply in probes)
            if require_password:
                assert (await http.post(_MCP, json=rpc, auth=("", _PASSWORD))).json()["result"] == {}
            else:
                assert (await http.get(f"{_API}/status")).status_code == 200
                denied = await http.post(_MCP, json=rpc, headers={"Origin": "https://untrusted.invalid"})
                assert denied.status_code == 403
            assert bundle.service._python._process is None

    asyncio.run(exercise())


def test_compute_quick_latex_matrix_summary_and_graph_spec(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (http, url, _):
            # 1. Definite LaTeX integral -> exact pi^2 - 4, numeric approx, and integrand graph.
            integral = await _post(http, "quick", latex=r"\int_{0}^{\pi} x^{2}\sin(x)\,dx")
            assert integral["ok"] and integral["kind"] == "calculus", integral
            assert integral["exact_result"] in {"pi**2 - 4", "-4 + pi**2"}
            assert r"\pi" in integral["result_latex"]
            assert integral["numeric"] == integral["numeric_approx"]
            assert abs(float(integral["numeric_approx"]) - 5.869604401089) < 1e-6
            assert integral["graph"] is not None and len(integral["graph"]["curves"]) == 1
            assert integral["receipt_id"].startswith("rcpt_")

            # 1b. Infinite sum, limit & direct plot(...) call in LaTeX/ASCII.
            series = await _post(http, "quick", latex=r"\sum_{n=1}^{\infty} \frac{1}{n^{2}}")
            assert series["ok"] and series["exact_result"] == "pi**2/6", series
            lim = await _post(http, "quick", latex=r"\lim_{x \to 0} \frac{\sin(x)}{x}")
            assert lim["ok"] and lim["exact_result"] == "1", lim
            plotted = await _post(http, "quick", latex=r"plot(\sin(x), \cos(x))")
            assert plotted["ok"] and plotted["kind"] == "plot", plotted
            assert plotted["graph"] is not None and len(plotted["graph"]["curves"]) == 2

            # 1c. Thick CAS commands: solve, factor, expand, simplify, series, diff, integrate, limit, rref/det/inv/eig, binom/factorial.
            solved = await _post(http, "quick", latex=r"\operatorname{solve}\left(x^{2} - 5x + 6 = 0, x\right)")
            assert solved["ok"] and solved["kind"] == "solve" and "2" in solved["exact_result"] and "3" in solved["exact_result"], solved
            factored = await _post(http, "quick", latex=r"factor(x^4 - 1)")
            assert factored["ok"] and "(x - 1)" in factored["exact_result"], factored
            expanded = await _post(http, "quick", latex=r"expand((x + 1)^3)")
            assert expanded["ok"] and "3*x**2" in expanded["exact_result"], expanded
            ser = await _post(http, "quick", latex=r"series(\sin(x), x, 0, 6)")
            assert ser["ok"] and "x**3/6" in ser["exact_result"] and ser["graph"] is not None, ser
            rref = await _post(http, "quick", latex=r"rref(\begin{bmatrix}1&2&3\\2&4&6\end{bmatrix})")
            assert rref["ok"] and rref["kind"] == "rref" and "pivots = [0]" in rref["exact_result"], rref
            comb = await _post(http, "quick", latex=r"\binom{5}{2} + 4!")
            assert comb["ok"] and comb["exact_result"] == "34", comb

            # 2. LaTeX derivative -> plots both f'(x) and f(x).
            deriv = await _post(http, "quick", latex=r"\frac{d}{dx}\left(x^{3}\right)")
            assert deriv["ok"] and deriv["exact_result"] == "3*x**2", deriv
            assert deriv["graph"] is not None and len(deriv["graph"]["curves"]) == 2

            # 3. LaTeX claim refutation -> branch-cut warning, negative witness, shaded x>=0 graph.
            claim = await _post(http, "quick", latex=r"\sqrt{x^{2}} = x")
            assert claim["ok"] and claim["agreement"] == "refuted", claim
            assert claim["counterexamples"][0]["assignment"] == {"x": "-2"}
            assert claim["graph"] is not None
            assert claim["graph"]["shadeFromX"] == 0.0
            assert claim["graph"]["witness"]["x"] == -2.0
            assert len(claim["graph"]["curves"]) == 2

            # 4. LaTeX matrix -> exact & SciPy cross-check + KaTeX matrix_summary.
            mat = await _post(http, "quick", latex=r"\begin{bmatrix} 2 & 1 \\ 1 & 2 \end{bmatrix}")
            assert mat["ok"] and mat["kind"] == "matrix" and mat["agreement"] == "agreed", mat
            ms = mat["matrix_summary"]
            assert ms is not None and ms["shape"] == [2, 2] and ms["rank"] == 2
            assert ms["is_square"] and not ms["is_singular"] and ms["is_symmetric"] and ms["positive_definite"]
            assert ms["det_latex"] == "3" and ms["trace_latex"] == "4"
            assert ms["inverse_latex"] and ms["eigvals_latex"]

            # 5. Singular matrix -> pinv_latex populated.
            sing = await _post(http, "quick", latex=r"\begin{bmatrix} 1 & 2 \\ 2 & 4 \end{bmatrix}")
            assert sing["ok"] and sing["matrix_summary"]["is_singular"] is True
            assert sing["matrix_summary"]["pinv_latex"]

            # 6. LaTeX-aware inspect endpoint handles equation, matrix, integral & instant numeric preview without spawning worker.
            insp_eq = await _post(http, "inspect", expr=r"\sqrt{x^{2}} = x")
            assert insp_eq["ok"] and insp_eq["kind"] == "claim" and insp_eq["preview_kind"] == "claim"
            assert any(d["code"] == "branch_cut_assumption" for d in insp_eq["diagnostics"])
            insp_mat = await _post(http, "inspect", expr=r"\begin{bmatrix} 1 & 0 \\ 0 & 1 \end{bmatrix}")
            assert insp_mat["ok"] and insp_mat["kind"] == "matrix" and insp_mat["preview_kind"] == "matrix" and insp_mat["shape"] == [2, 2]
            insp_num = await _post(http, "inspect", expr=r"7 + 2")
            assert insp_num["ok"] and insp_num["preview_value"] == "= 9", insp_num
            insp_int = await _post(http, "inspect", expr=r"\int_{0}^{\pi} \sin(x)\,dx")
            assert insp_int["ok"] and insp_int["preview_kind"] == "integral", insp_int

            # 7. MCP tools compute_matrix and compute_verify also return matrix_summary and graph.
            async with streamable_http_client(url + _MCP) as streams:
                async with ClientSession(*streams[:2]) as session:
                    await session.initialize()
                    m_res = await session.call_tool("compute_matrix", {"matrix": [[2, 1], [1, 2]]})
                    assert not m_res.is_error and m_res.structured_content is not None
                    assert m_res.structured_content["matrix_summary"]["det_latex"] == "3"
                    v_res = await session.call_tool("compute_verify", {"lhs": r"\sqrt{x^2}", "rhs": "x"})
                    assert not v_res.is_error and v_res.structured_content is not None
                    assert v_res.structured_content["agreement"] == "refuted"
                    assert v_res.structured_content["graph"]["witness"]["x"] == -2.0

            # 8. Empty quick input fails cleanly without HTTP 500.
            empty = await _post(http, "quick", latex="   ")
            assert empty["ok"] is False and empty["diagnostics"][0]["code"] == "empty_input"

    asyncio.run(asyncio.wait_for(exercise(), timeout=60.0))



async def _job_output(client: httpx.AsyncClient, job_id: str, text: str) -> dict:
    async with asyncio.timeout(12):
        while True:
            response = await client.get(f"{_API}/jobs/{job_id}")
            assert response.status_code == 200, response.text
            job = response.json()["job"]
            if text in job["output_tail"]:
                return job
            assert job["running"], job
            await asyncio.sleep(0.05)


def test_compute_http_jobs_wait_cancel_and_worker_reuse(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (client, _, _):
            inline = await _post(client, "quick", expr="1+2")
            assert inline["normalized"] == "3" and inline["job_status"] == "completed" and not inline["running"]
            work = "import time\nprint('live-marker')\ntime.sleep(1.5)\nresult = 7"
            started = await client.post(f"{_API}/eval", json={"code": work, "wait_s": 0.02, "save_plots": False})
            assert started.status_code == 202, started.text
            job_id = started.json()["job_id"]
            active = await _job_output(client, job_id, "live-marker")
            assert active["health"]["alive"] and active["health"]["output_bytes"] > 0
            pid = active["health"]["pid"]
            queued = await client.post(f"{_API}/eval", json={"code": "result = 999", "wait_s": 0})
            assert queued.status_code == 202 and queued.json()["job_status"] == "queued"
            other_id = queued.json()["job_id"]
            listed = (await client.get(f"{_API}/jobs?status=active&engine=python")).json()["jobs"]
            assert {j["job_id"] for j in listed} == {job_id, other_id}
            status = (await client.get(f"{_API}/status")).json()
            assert status["python"]["runtime"]["active_job_id"] == job_id
            assert status["python"]["runtime"]["queue_depth"] == 1
            canceled = await client.post(f"{_API}/jobs/{other_id}/cancel", json={"reason": "unneeded duplicate"})
            assert canceled.json()["job"]["job_status"] == "canceled"
            assert canceled.json()["job"]["cancel_reason"] == "unneeded duplicate"
            pending = await client.post(f"{_API}/jobs/{job_id}/wait", json={"wait_s": 0.01, "tail_chars": 4})
            pending_job = pending.json()["job"]
            assert pending_job["running"] and pending_job["output_tail"] == "ker\n"
            finished = (await client.post(f"{_API}/jobs/{job_id}/wait", json={"wait_s": 10})).json()
            assert finished["job_status"] == "completed" and finished["result"]["normalized"] == "7"
            assert finished["job"]["receipt_id"].startswith("rcpt_")
            assert (await client.get(f"{_API}/status")).json()["python"]["runtime"]["pid"] == pid
            assert (await client.get(f"{_API}/jobs/cjob_unknown")).status_code == 404
            assert (await client.post(f"{_API}/jobs/{job_id}/wait", json={"wait_s": "invalid"})).status_code == 400

    asyncio.run(asyncio.wait_for(exercise(), 25))


def test_compute_mcp_background_liveness_cancel_and_crash(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with _serve(tmp_path) as (client, url, _):
            async with streamable_http_client(url + _MCP) as streams:
                async with ClientSession(*streams[:2]) as session:
                    await session.initialize()

                    async def call(name: str, **args) -> dict:
                        result = await session.call_tool(name, args)
                        assert not result.is_error, result.content
                        return result.structured_content

                    code = "import time\nprint('running-mcp')\ntime.sleep(60)"
                    handle = await call("compute_eval", code=code, wait_s=0, save_plots=False)
                    job_id = handle["job_id"]
                    assert handle["running"] and handle["status"] == "running"
                    active = await _job_output(client, job_id, "running-mcp")
                    state = await call("compute_job_status", job_id=job_id, tail_chars=4)
                    assert active["health"]["pid"] == state["health"]["pid"] and state["output_tail"] == "mcp\n"
                    pending = await call("compute_job_wait", job_id=job_id, wait_s=0.05)
                    assert pending["running"] and pending["health"]["stall_signal"] == "none"
                    assert (await call("compute_jobs", status="active"))["jobs"][0]["job_id"] == job_id
                    canceled = await call("compute_job_cancel", job_id=job_id, reason="test operator cancellation")
                    assert canceled["job_status"] == "canceled" and canceled["cancel_reason"] == "test operator cancellation"
                    crashed = await call("compute_eval", code="import os, sys\nprint('crash hint', file=sys.stderr)\nos._exit(7)",
                                         wait_s=0, save_plots=False)
                    failed = await call("compute_job_wait", job_id=crashed["job_id"], wait_s=10)
                    assert failed["job_status"] == "failed" and "exit code 7" in failed["error"]
                    assert "crash hint" in failed["output_tail"]
                    history = (await call("compute_jobs", status="canceled", engine="python"))["jobs"]
                    assert [job["job_id"] for job in history] == [job_id]

    asyncio.run(asyncio.wait_for(exercise(), 25))


def test_compute_watch_initial_snapshot_and_cursor_replay(tmp_path: Path) -> None:
    async def event(lines) -> tuple[str, str, dict]:
        fields = {}
        async for line in lines:
            if not line and "event" in fields:
                return fields.get("id", ""), fields["event"], json.loads(fields["data"])
            key, sep, value = line.partition(":")
            if sep and key:
                fields[key] = value.removeprefix(" ")
        raise AssertionError("SSE ended before delivering an event")

    async def exercise() -> None:
        async with _serve(tmp_path) as (client, _, _):
            async with client.stream("GET", f"{_API}/watch") as stream:
                assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
                lines = stream.aiter_lines()
                _, kind, snapshot = await event(lines)
                assert kind == "compute_snapshot" and not snapshot["active_jobs"] and "python" in snapshot["engines"]
                cursor, kind, _ = await event(lines)
                assert kind == "watch_sync" and cursor == "0"
                result = await _post(client, "quick", expr="2+3")
                while True:
                    seq, kind, data = await event(lines)
                    if kind == "compute_job" and data["job_id"] == result["job_id"] and not data["running"]:
                        assert data["job"]["result"]["normalized"] == "5" and "health" in data["job"]
                        break
            async with client.stream("GET", f"{_API}/watch?after=999999", headers={"Last-Event-ID": str(int(seq) - 1)}) as replay:
                read_seq, kind, data = await event(replay.aiter_lines())
                assert read_seq == seq and kind == "compute_job" and data["job_id"] == result["job_id"]
            async with client.stream("GET", f"{_API}/watch?after=999999") as resync:
                _, kind, snapshot = await event(resync.aiter_lines())
                assert kind == "resync" and "engines" in snapshot and not snapshot["active_jobs"]

    asyncio.run(asyncio.wait_for(exercise(), 25))
