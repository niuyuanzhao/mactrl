"""Targeted regression tests for Wave 3B Compute consolidation and safety fixes."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import threading
import time
from typing import Any

import pytest

from mpcompute import latex as latex_mod
from mpcompute.latex import ParsedComputeInput, parse_input
from mpcompute.lean import (
    MAX_LSP_HEADER_BYTES,
    LeanLspClient,
    LeanSnippetVerifier,
    diagnostics_for,
    goal_failure,
)
from mpcompute.mcp_server import create_compute_mcp_server
from mpcompute.models import ComputeResult, EngineRun
from mpcompute.python_engine import _finish_cas
from mpcompute.service import ComputeService, quick_payload
from mpcore.process import ProcessResult


def _write_fake_lsp(path: Path, body: str) -> str:
    script = f"#!{sys.executable}\n{body}\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return str(path)


_FAKE_GOOD_LSP = r"""
import json, os, sys

stdin = sys.stdin.buffer
stdout = sys.stdout.buffer

def send(obj):
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    stdout.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    stdout.flush()

def read_msg():
    hdr = bytearray()
    while b"\r\n\r\n" not in hdr:
        ch = stdin.read(1)
        if not ch:
            return None
        hdr.extend(ch)
    length = 0
    for line in hdr.decode("ascii").split("\r\n"):
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip())
    body = stdin.read(length)
    return json.loads(body.decode("utf-8"))

while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}})
    elif method == "textDocument/didOpen":
        uri = msg["params"]["textDocument"]["uri"]
        send({
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {
                "uri": uri,
                "diagnostics": [{
                    "severity": 2,
                    "range": {"start": {"line": 1, "character": 2}},
                    "message": f"pid={os.getpid()}",
                }],
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "$/lean/fileProgress",
            "params": {"textDocument": {"uri": uri}, "processing": []},
        })
    elif method == "$/lean/plainGoal":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"goals": [f"pid:{os.getpid()}"], "rendered": "ok"}})
    elif method == "$/lean/plainTermGoal":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"goal": "Nat"}})
"""


def test_lean_lsp_stale_idle_timer_cannot_kill_freshly_used_child(tmp_path: Path) -> None:
    """A canceled idle timer blocked on the resident lock must not retire a freshly reused Lean LSP child."""
    fake_lean = _write_fake_lsp(tmp_path / "fake_lean_good.py", _FAKE_GOOD_LSP)
    client = LeanLspClient(idle_timeout_s=5.0)
    try:
        r1 = client.inspect_goal(
            binary=fake_lean,
            cwd=tmp_path / "sb",
            env=dict(os.environ),
            code="theorem a : True := trivial\n",
            line=0,
            character=0,
            timeout_s=5.0,
        )
        assert r1["ok"] is True, r1
        pid1 = client.status()["pid"]
        assert pid1 is not None and r1["goals"] == [f"pid:{pid1}"]
        stale_gen = client._resident._generation

        # Hold the lock briefly by simulating a second in-flight call while the stale timer fires.
        # Because ResidentProcess bumps generation under lock, _expire_idle(stale_gen) must be a no-op.
        r2 = client.inspect_goal(
            binary=fake_lean,
            cwd=tmp_path / "sb",
            env=dict(os.environ),
            code="theorem b : True := trivial\n",
            line=0,
            character=0,
            timeout_s=5.0,
        )
        assert r2["ok"] is True, r2
        assert client.status()["pid"] == pid1

        client._resident._expire_idle(stale_gen)
        assert client.status()["running"] is True
        assert client.status()["pid"] == pid1

        # Next query still reuses the exact same child process.
        r3 = client.inspect_goal(
            binary=fake_lean,
            cwd=tmp_path / "sb",
            env=dict(os.environ),
            code="theorem c : True := trivial\n",
            line=0,
            character=0,
            timeout_s=5.0,
        )
        assert r3["ok"] is True and r3["goals"] == [f"pid:{pid1}"]
    finally:
        client.close()
    assert client.status()["running"] is False


def test_lean_lsp_bounded_header_cap_rejects_unterminated_header(tmp_path: Path) -> None:
    """Unbounded LSP header bytes without ``\\r\\n\\r\\n`` fail cleanly at MAX_LSP_HEADER_BYTES."""
    bad_header_lsp = _write_fake_lsp(
        tmp_path / "fake_lean_bad_header.py",
        f"import sys\nsys.stdout.buffer.write(b'X' * ({MAX_LSP_HEADER_BYTES} + 256))\nsys.stdout.buffer.flush()\n",
    )
    client = LeanLspClient(idle_timeout_s=5.0)
    try:
        res = client.inspect_goal(
            binary=bad_header_lsp,
            cwd=tmp_path / "sb",
            env=dict(os.environ),
            code="theorem t : True := trivial\n",
            line=0,
            character=0,
            timeout_s=3.0,
        )
        assert res["ok"] is False
        assert res["status"] == "failed"
        assert "header exceeded" in res["error"].lower()
        assert client.status()["running"] is False
    finally:
        client.close()


def test_lean_lsp_write_and_lock_deadlines_bound_wedged_pipes(tmp_path: Path) -> None:
    """Wedged stdin pipe write and lock contention both fail within the caller's monotonic deadline."""
    wedged_lsp = _write_fake_lsp(
        tmp_path / "fake_lean_wedged.py",
        "import time\ntime.sleep(30)\n",
    )
    client = LeanLspClient(idle_timeout_s=5.0)
    try:
        # 1. Wedged stdin write: send a large code payload (> pipe buffer) to a server that never reads stdin.
        started = time.monotonic()
        res_write = client.inspect_goal(
            binary=wedged_lsp,
            cwd=tmp_path / "sb",
            env=dict(os.environ),
            code="x" * (512 * 1024),
            line=0,
            character=0,
            timeout_s=0.35,
        )
        elapsed_write = time.monotonic() - started
        assert res_write["ok"] is False and res_write["status"] == "timeout", res_write
        assert elapsed_write < 2.5
        assert client.status()["running"] is False

        # 2. Lock contention deadline: hold the resident lock from another thread; inspect_goal must time out promptly.
        acquired = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with client._resident._lock:
                acquired.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        assert acquired.wait(timeout=2.0)
        try:
            lock_start = time.monotonic()
            res_lock = client.inspect_goal(
                binary=wedged_lsp,
                cwd=tmp_path / "sb",
                env=dict(os.environ),
                code="theorem t : True := trivial\n",
                line=0,
                character=0,
                timeout_s=0.2,
            )
            lock_elapsed = time.monotonic() - lock_start
        finally:
            release.set()
            holder.join(timeout=2.0)

        assert res_lock["ok"] is False and res_lock["status"] == "timeout", res_lock
        assert lock_elapsed < 1.5
    finally:
        client.close()


def test_lean_diagnostic_and_failure_helpers() -> None:
    """diagnostics_for and goal_failure preserve URI matching, coordinates, and exact error payload shape."""
    uri = "file:///tmp/test.lean"
    frame = {
        "method": "textDocument/publishDiagnostics",
        "params": {
            "uri": uri,
            "diagnostics": [
                {"severity": 1, "range": {"start": {"line": 3, "character": 4}}, "message": "type mismatch"},
                "ignore-non-dict",
            ],
        },
    }
    assert diagnostics_for(uri, frame) == [
        {"severity": 1, "line": 3, "character": 4, "message": "type mismatch"}
    ]
    assert diagnostics_for("file:///tmp/other.lean", frame) is None
    assert diagnostics_for(uri, {"method": "$/lean/fileProgress", "params": {}}) is None

    failed = goal_failure("timeout", "exceeded", [{"severity": 2}], (1, 5), 42)
    assert failed == {
        "ok": False,
        "status": "timeout",
        "error": "exceeded",
        "goals": [],
        "rendered": "",
        "term_goal": "",
        "diagnostics": [{"severity": 2}],
        "line": 1,
        "character": 5,
        "elapsed_ms": 42,
    }


def test_passive_status_never_spawns_lean_version_or_warm_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ComputeService.status() is strictly passive on a cold cache; probe=True explicitly runs lean --version."""
    binary = tmp_path / "lean"
    binary.write_text("#!/bin/sh\necho 'Lean (version 4.99.0)'\n", encoding="utf-8")
    binary.chmod(0o755)
    runner_calls: list[list[str]] = []

    def counting_runner(argv, **_kwargs):
        runner_calls.append(list(argv))
        return ProcessResult(
            argv=list(argv),
            returncode=0,
            stdout=b"Lean (version 4.99.0)\n",
            stderr=b"",
            timed_out=False,
            duration_ms=1.0,
        )

    spawned_threads: list[str] = []
    real_thread_start = threading.Thread.start

    def spy_start(self: threading.Thread) -> None:
        spawned_threads.append(self.name)
        real_thread_start(self)

    monkeypatch.setattr(threading.Thread, "start", spy_start)

    svc = ComputeService(root=tmp_path / "compute", lean_sandbox=tmp_path / "sb", lean_executable=str(binary))
    svc._lean._runner = counting_runner
    try:
        passive = svc.status()
        assert passive["ok"] is True
        assert passive["lean"]["available"] is True
        assert passive["lean"]["binary"] == str(binary)
        assert passive["lean"]["version"] == ""
        assert runner_calls == []
        assert "lean-status-warm" not in spawned_threads

        probed = svc.status(probe=True)
        assert probed["lean"]["version"] == "Lean (version 4.99.0)"
        assert len(runner_calls) == 1
        assert runner_calls[0] == [str(binary), "--version"]

        # Subsequent passive status returns the freshly cached version without re-spawning.
        cached_passive = svc.status()
        assert cached_passive["lean"]["version"] == "Lean (version 4.99.0)"
        assert len(runner_calls) == 1
    finally:
        svc.close()


def test_parse_input_precedence_no_double_matrix_parse_and_quick_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """parse_input honors CAS > matrix > relation > eval, avoids double matrix parsing, and matches quick_payload."""
    # Precedence checks
    assert parse_input("").kind == "empty"
    cas = parse_input("solve(x^2 - 1 = 0, x)")
    assert cas.kind == "cas" and cas.command == "solve" and cas.args == ("x^2 - 1 = 0", "x")
    plot = parse_input(r"plot(\sin(x), \cos(x))")
    assert plot.kind == "plot" and plot.command == "plot"
    mat = parse_input(r"\begin{bmatrix}1&2\\3&4\end{bmatrix}")
    assert mat.kind == "matrix" and mat.matrix == (("1", "2"), ("3", "4"))
    bad_mat = parse_input("x + 1", mode="matrix")
    assert bad_mat.kind == "matrix" and bad_mat.matrix is None
    rel = parse_input(r"x^2 = 4")
    assert rel.kind == "relation" and rel.lhs == "x^2" and rel.relation == "==" and rel.rhs == "4"
    forced_rel = parse_input("x^2 - 1", mode="verify")
    assert forced_rel.kind == "relation" and forced_rel.lhs == "x^2 - 1" and forced_rel.rhs == "0"
    explicit_rhs = parse_input("solve(x)", rhs="y", relation="<=")
    assert explicit_rhs.kind == "relation" and explicit_rhs.lhs == "solve(x)" and explicit_rhs.rhs == "y" and explicit_rhs.relation == "<="
    ev = parse_input("x^2 + 1")
    assert ev.kind == "eval"

    # Relation fall-through must NOT invoke parse_latex_matrix a second time.
    matrix_calls = 0
    real_parse_matrix = latex_mod.parse_latex_matrix

    def counting_parse_matrix(text: str):
        nonlocal matrix_calls
        matrix_calls += 1
        return real_parse_matrix(text)

    monkeypatch.setattr(latex_mod, "parse_latex_matrix", counting_parse_matrix)
    parsed_rel = parse_input("x + 1 = 2")
    assert parsed_rel.kind == "relation"
    assert matrix_calls == 1

    # quick_payload preserves exact/numeric/result_latex/input_latex shape.
    sample = ComputeResult(
        ok=True,
        kind="eval",
        normalized="42",
        latex="42",
        runs=[EngineRun(engine="sympy", ok=True, result="42", latex="42")],
    )
    shaped = quick_payload(sample, ParsedComputeInput(kind="eval", raw="40+2"), numeric="42")
    assert shaped["input_latex"] == "40+2"
    assert shaped["exact_result"] == "42"
    assert shaped["result_latex"] == "42"
    assert shaped["numeric"] == "42"
    assert shaped["numeric_approx"] == "42"

    # record=False in quick_compute produces no receipt and inspect spawns no worker.
    svc = ComputeService(root=tmp_path / "compute")
    try:
        insp = svc.inspect(r"x^2 = 4")
        assert insp["ok"] is True and insp["kind"] == "claim"
        assert svc._python._process is None
        assert svc.library.list_receipts() == []

        unrecorded = svc.quick_compute(expr="2 + 3", record=False)
        assert unrecorded["ok"] is True and unrecorded["exact_result"] == "5"
        assert unrecorded["receipt_id"] == ""
        assert svc.library.list_receipts() == []
    finally:
        svc.close()


def test_finish_cas_packing_omits_numeric_for_matrix_and_preserves_warnings() -> None:
    """_finish_cas packs matrix runs without numeric and symbolic runs with numeric + optional graph."""
    mat_res = ComputeResult(ok=False, kind="inv", agreement="failed")
    packed_mat = _finish_cas(mat_res, "Matrix([[1]])", r"\left[\begin{matrix}1\end{matrix}\right]")
    assert packed_mat.ok is True
    assert packed_mat.agreement == "single_engine"
    assert packed_mat.runs[0].details == {"exact": "Matrix([[1]])"}
    assert "numeric" not in packed_mat.runs[0].details

    sym_res = ComputeResult(ok=False, kind="solve", agreement="failed")
    packed_sym = _finish_cas(sym_res, "[2]", "x = 2", numeric="2", graph={"curves": []})
    assert packed_sym.ok is True and packed_sym.graph == {"curves": []}
    assert packed_sym.runs[0].details == {"exact": "[2]", "numeric": "2"}


def test_mcp_tool_names_annotations_and_schemas_parity(tmp_path: Path) -> None:
    """Every MCP tool preserves exact name, annotations, required fields, and parameter schemas."""
    svc = ComputeService(root=tmp_path / "mcp-schema")
    server = create_compute_mcp_server(svc)
    try:
        tools = asyncio.run(server.list_tools())
    finally:
        svc.close()

    by_name = {tool.name: tool for tool in tools}
    expected_read_only = {
        "compute_status",
        "compute_eval",
        "compute_verify",
        "compute_matrix",
        "compute_sage",
        "compute_julia",
        "compute_octave",
        "lean_verify",
        "lean_goal",
        "library_search",
        "library_call",
        "library_verify",
        "receipt_get",
        "compute_job_wait",
        "compute_job_status",
        "compute_jobs",
    }
    assert set(by_name) == expected_read_only | {"library_register", "compute_job_cancel"}

    for name in expected_read_only:
        ann = by_name[name].annotations
        assert ann is not None
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False
        assert ann.idempotent_hint is True
        assert ann.open_world_hint is False

    reg_ann = by_name["library_register"].annotations
    assert reg_ann is not None
    assert reg_ann.read_only_hint is False
    assert reg_ann.destructive_hint is False
    assert reg_ann.idempotent_hint is True
    assert reg_ann.open_world_hint is False

    assert by_name["compute_status"].input_schema == {"properties": {}, "type": "object"}
    assert by_name["compute_eval"].input_schema["required"] == ["code"]
    assert set(by_name["compute_eval"].input_schema["properties"]) == {"code", "inputs", "timeout_s", "save_plots", "wait_s", "max_runtime_s"}
    assert by_name["compute_verify"].input_schema["required"] == ["lhs", "rhs"]
    assert set(by_name["compute_verify"].input_schema["properties"]) == {
        "lhs", "rhs", "relation", "assumptions", "kind", "variable",
        "cross_check_sage", "sage_algorithm", "timeout_s", "wait_s", "max_runtime_s",
    }
    assert by_name["compute_matrix"].input_schema["required"] == ["matrix"]
    assert set(by_name["compute_matrix"].input_schema["properties"]) == {"matrix", "timeout_s", "wait_s", "max_runtime_s"}
    assert by_name["compute_sage"].input_schema["required"] == ["code"]
    assert by_name["lean_verify"].input_schema["required"] == ["code"]
    assert by_name["lean_goal"].input_schema["required"] == ["code", "line", "character"]
    assert by_name["library_call"].input_schema["required"] == ["artifact_id"]
    assert by_name["library_register"].input_schema["required"] == ["artifact_id", "title", "code"]
    assert by_name["receipt_get"].input_schema["required"] == ["receipt_id"]
    assert "required" not in by_name["library_search"].input_schema
    assert "required" not in by_name["library_verify"].input_schema
