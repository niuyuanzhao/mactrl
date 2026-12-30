"""Julia and Octave through the service, against the installed engines (skipped where they are missing)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mpcompute.operations import COMPUTE_OPERATIONS
from mpcompute.octave_engine import OctaveComputeWorker
from mpcompute.service import ComputeService
from mpcompute.toolchains import find_octave_executable, julia_paths, read_julia_environment
from mpcore.process import ProcessResult

needs_julia = pytest.mark.skipif(read_julia_environment(julia_paths()) is None, reason="managed Julia is not set up")
needs_octave = pytest.mark.skipif(find_octave_executable() is None, reason="Octave is not installed")


@pytest.fixture(scope="module")
def service(tmp_path_factory: pytest.TempPathFactory):
    svc = ComputeService(root=tmp_path_factory.mktemp("compute"), julia_root=julia_paths().root)
    yield svc
    svc.close()


def _optimization(result) -> list[dict]:
    return result.runs[0].details.get("optimization", [])


@needs_julia
def test_julia_reports_each_solved_model(service: ComputeService) -> None:
    solved = service.run_julia(
        "best = Model(HiGHS.Optimizer)\nset_silent(best)\n@variable(best, 0 <= x <= 4, Int)\n"
        "@constraint(best, 2x <= 7)\n@objective(best, Max, 5x)\noptimize!(best)\nvalue(x)", timeout_s=120)
    assert solved.ok, solved.diagnostics
    assert solved.normalized == "3.0" and solved.runs[0].details["value"] == 3.0
    (row,) = _optimization(solved)
    assert (row["model"], row["solver"], row["termination_status"], row["objective_value"]) == ("best", "HiGHS", "OPTIMAL", 15)
    impossible = service.run_julia(
        "m = Model(HiGHS.Optimizer)\nset_silent(m)\n@variable(m, x <= 1)\n@constraint(m, x >= 2)\noptimize!(m)")
    assert impossible.ok and _optimization(impossible)[0]["termination_status"] == "INFEASIBLE"
    # A model that is never solved is not reported as a result.
    assert _optimization(service.run_julia("m = Model()\n@variable(m, x)\nnothing")) == []


@needs_julia
def test_julia_runs_are_isolated_and_errors_are_readable(service: ComputeService) -> None:
    assert service.run_julia("leftover = 41\nleftover + 1", timeout_s=120).normalized == "42"
    assert service.run_julia("@isdefined(leftover)").normalized == "false"
    assert service.run_julia("sum(inputs[\"xs\"]) * inputs[\"k\"]", inputs={"xs": [1, 2, 3.5], "k": 2}).normalized == "13.0"
    # NLopt exports its own `optimize!`; JuMP's stays the one that `optimize!(model)` means.
    both = service.run_julia("using NLopt\nm = Model(HiGHS.Optimizer)\nset_silent(m)\n@variable(m, x >= 1)\n"
                             "@objective(m, Min, x)\noptimize!(m)\nvalue(x)", timeout_s=120)
    assert both.normalized == "1.0", both.diagnostics
    failed = service.run_julia("sqrt(-1.0)")
    assert not failed.ok and failed.diagnostics[0].code == "julia_error" and "DomainError" in failed.diagnostics[0].message
    assert service.run_julia("println(\"seen\"); [1.0, NaN]").runs[0].details == {}
    assert service.run_julia("nothing").diagnostics[0].code == "nothing_computed"
    assert "timed out" in service.run_julia("while true end", timeout_s=2).runs[0].error
    assert service.run_julia("1 + 1", timeout_s=120).normalized == "2", "a new worker replaces the stopped one"


@needs_octave
def test_octave_values_inputs_errors_and_plots(service: ComputeService) -> None:
    product = service.run_octave("[1 2; 3 4] * [5; 6]")
    assert product.normalized == "[17;39]" and product.runs[0].details["value"] == [17, 39]
    assert service.run_octave("result = sum(inputs.xs) * inputs.k", inputs={"xs": [1, 2, 3.5], "k": 2}).normalized == "13"
    assert service.run_octave("1;\nfunction y = sq(x)\n  y = x^2;\nend\nsq(7)").normalized == "49"
    failed = service.run_octave("x = 1;\nmissing_function(x)")
    assert not failed.ok and "missing_function" in failed.runs[0].error and "line 2" in failed.runs[0].error
    # JSON has no complex numbers, NaN or Inf: such results keep their text and carry no decoded value.
    for code in ("roots([1 0 1])", "[1 NaN]", "s.a = 1i; result = s", "{1, Inf}"):
        run = service.run_octave(code)
        assert run.ok and "value" not in run.runs[0].details, code
    assert "timed out" in service.run_octave("while true, end", timeout_s=2).runs[0].error
    unsaved = service.run_octave("plot(1:3);", save_plots=False)
    assert unsaved.ok and unsaved.artifacts == []


@needs_octave
def test_octave_saves_every_figure(service: ComputeService) -> None:
    drawn = service.run_octave("plot(1:3);\nfigure;\nbar([1 2]);", timeout_s=90)
    assert drawn.ok, drawn.diagnostics
    assert len(drawn.artifacts) == 2 and drawn.diagnostics == []
    assert all(Path(path).parent == service.outputs_dir and Path(path).read_bytes()[:4] == b"\x89PNG"
               for path in drawn.artifacts)


def test_octave_uses_the_qt_build_only_for_drawing(tmp_path: Path) -> None:
    for name in ("octave", "octave-cli"):
        (tmp_path / name).write_text("#!/bin/sh\nexit 0\n")
        (tmp_path / name).chmod(0o755)
    seen: list[str] = []

    def runner(argv, **kwargs):
        seen.append(Path(argv[0]).name)
        return ProcessResult(argv=list(argv), returncode=3, stdout=b"", stderr=b"boom", timed_out=False, duration_ms=0.0)

    worker = OctaveComputeWorker(str(tmp_path / "octave-cli"), runner=runner)
    assert worker.eval_octave("x = 1", artifact_dir=tmp_path / "out").error == "boom"
    worker.eval_octave("plot(x)", artifact_dir=tmp_path / "out")
    worker.eval_octave("plot(x)")
    assert seen == ["octave-cli", "octave", "octave-cli"]
    assert "Invalid inputs" in worker.eval_octave("1", inputs={"x": float("nan")}).error


_SAVED = {
    "julia": "function scaled(; a, b)\n    m = Model(HiGHS.Optimizer)\n    set_silent(m)\n    @variable(m, x >= a)\n"
             "    @objective(m, Min, b * x)\n    optimize!(m)\n    return objective_value(m)\nend",
    "octave": "function y = scaled(in)\n  y = in.a * in.b;\nend",
}


@pytest.mark.parametrize("engine", [pytest.param("julia", marks=needs_julia), pytest.param("octave", marks=needs_octave)])
def test_saved_code_is_checked_by_value(service: ComputeService, engine: str) -> None:
    spec = {"id": f"scaled-{engine}", "title": "Scaled bound", "engine": engine, "code": _SAVED[engine],
            "entrypoint": "scaled", "cases": [{"inputs": {"a": 2, "b": 3}, "expected": 6}]}
    stored = service.library_register(spec, timeout_s=120)
    assert stored["ok"], stored
    assert float(service.library_call(spec["id"], {"a": 5, "b": 2}).normalized) == 10
    wrong = service.library_register({**spec, "id": f"wrong-{engine}", "cases": [{"inputs": {"a": 2, "b": 3}, "expected": 7}]})
    assert not wrong["ok"]
    assert service.library_verify(spec["id"], timeout_s=120)["ok"]


def test_missing_engines_say_what_to_install(tmp_path: Path) -> None:
    svc = ComputeService(root=tmp_path / "lib", julia_root=tmp_path / "none", octave_bin=str(tmp_path / "missing"))
    try:
        assert "not provisioned" in svc.run_julia("1").runs[0].error
        assert svc.status()["julia"]["provisioned"] is False
    finally:
        svc.close()



@needs_julia
def test_julia_background_tails_c_solver_output_before_return(service: ComputeService) -> None:
    async def exercise() -> None:
        async with service.jobs.subscribe() as watch:
            handle = await COMPUTE_OPERATIONS["julia"].invoke(service, {
                "code": 'ccall(:puts, Cint, (Cstring,), "solver progress")\nsleep(3)\n42',
                "wait_s": 0,
                "max_runtime_s": 45,
            })
            async with asyncio.timeout(30):
                while True:
                    event = await watch.get()
                    if event.event != "compute_job" or event.data["job_id"] != handle["job_id"]:
                        continue
                    assert event.data["running"], event.data
                    if "solver progress" in event.data["output_tail"]:
                        assert event.data["health"]["alive"]
                        break
            completed = await service.jobs.wait(handle["job_id"], 15)
            assert completed["job_status"] == "completed" and completed["result"]["normalized"] == "42"

    asyncio.run(exercise())
