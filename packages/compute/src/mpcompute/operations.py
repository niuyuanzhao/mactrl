"""Shared request schemas and operation descriptors for Compute HTTP and MCP transports."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path
import re
from typing import Annotated, Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from mpcompute.jobs import wait_window
from mpcompute.models import Assumption, ComputeArtifactSpec, ComputeResult
from mpcompute.service import ComputeService

_TIMEOUT = Annotated[float, Field(gt=0, allow_inf_nan=False)]
_WAIT = Annotated[float, Field(allow_inf_nan=False)]
_OUTPUT_FILENAME = re.compile(r"[A-Za-z0-9._-]+\.png")
_OUTPUT_URL = "/api/compute/output/"
_REGISTER_OPTIONS = ("require_verified", "overwrite", "timeout_s")


class ComputeRequestBody(BaseModel):
    """Strict base model shared by Compute HTTP and MCP operation descriptors."""

    model_config = ConfigDict(extra="forbid", strict=True)


class InspectRequest(ComputeRequestBody):
    """Request parameters for expression/matrix/claim passive inspection."""

    expr: str; rhs: str = ""; relation: str = "=="; assumptions: list[Assumption] = Field(default_factory=list)


class JobRequest(ComputeRequestBody):
    """Shared inline wait and optional execution lifetime for background-capable operations."""

    wait_s: _WAIT = 20.0
    max_runtime_s: _TIMEOUT | None = None
    timeout_s: _TIMEOUT | None = None


class JobWaitRequest(ComputeRequestBody):
    """Bounded waiting and output tail selection for an existing job."""

    wait_s: _WAIT = 25.0
    tail_chars: int = 4000


class JobCancelRequest(ComputeRequestBody):
    """An optional operator rationale for canceling a job."""

    reason: str = ""


class QuickRequest(JobRequest):
    """Request parameters for the ``quick_compute`` fast path."""

    latex: str = ""; ascii: str = ""; expr: str = ""; mode: str = "auto"
    assumptions: list[Assumption] = Field(default_factory=list); variable: str = ""


class EvalRequest(JobRequest):
    """Request parameters for isolated Python math evaluation."""

    code: str; inputs: dict[str, Any] | None = None; save_plots: bool = True


class VerifyRequest(JobRequest):
    """Request parameters for symbolic/numeric/Sage claim verification."""

    lhs: str; rhs: str; relation: str = "=="; assumptions: list[Assumption] = Field(default_factory=list)
    kind: str = "identity"; variable: str = ""; cross_check_sage: bool = False
    sage_algorithm: str = "fricas"


class MatrixRequest(JobRequest):
    """Request parameters for exact + numerical matrix analysis."""

    matrix_data: list[list[str | int | float]] = Field(validation_alias="matrix")


class SageRequest(JobRequest):
    """Request parameters for isolated SageMath execution."""

    code: str; preparse: bool = True; inputs: dict[str, Any] | None = None


class JuliaRequest(JobRequest):
    """Request parameters for Julia + JuMP execution."""

    code: str; inputs: dict[str, Any] | None = None


class OctaveRequest(JobRequest):
    """Request parameters for GNU Octave execution."""

    code: str; inputs: dict[str, Any] | None = None; save_plots: bool = True


class LeanVerifyRequest(JobRequest):
    """Request parameters for two-pass Lean 4 snippet verification."""

    code: str; goal: str = ""


class LeanGoalRequest(JobRequest):
    """Request parameters for interactive Lean 4 LSP tactic goal inspection."""

    code: str; line: int = Field(ge=0); character: int = Field(ge=0)


class LibraryRegisterRequest(ComputeArtifactSpec, JobRequest):
    """Request parameters for saved-code artifact registration and verification."""

    id: str = Field(validation_alias=AliasChoices("artifact_id", "id"))
    require_verified: bool = True; overwrite: bool = True


class LibraryCallRequest(JobRequest):
    """Request parameters for executing a registered saved-code artifact."""

    artifact_id: str; inputs: dict[str, Any] | None = None


class LibraryVerifyRequest(JobRequest):
    """Request parameters for re-verifying one or all registered artifacts."""

    artifact_id: str = ""


class LibrarySearchRequest(ComputeRequestBody):
    """Request parameters for searching registered saved-code artifacts."""

    query: str = ""; category: str = ""; engine: str = ""; tag: str = ""; limit: int = Field(default=20, ge=0)


class ReceiptGetRequest(ComputeRequestBody):
    """Request parameters for fetching one immutable computation receipt."""

    receipt_id: str


def serialize_compute_result(
    service: ComputeService, result: Any, *, include_artifact_urls: bool = False, always_artifact_urls: bool = False,
) -> dict[str, Any]:
    """Serialize a ``ComputeResult`` or plain mapping, optionally attaching allowlisted HTTP PNG URLs."""
    if not isinstance(result, ComputeResult):
        return result
    payload = result.model_dump(mode="json")
    if include_artifact_urls:
        urls = [_OUTPUT_URL + p.name for item in payload["artifacts"]
                if (p := Path(item)).parent == service.outputs_dir and _OUTPUT_FILENAME.fullmatch(p.name)]
        if always_artifact_urls or urls:
            payload["artifact_urls"] = urls
    return payload


def _call_register(service: ComputeService, **kwargs: Any) -> dict[str, Any]:
    return service.library_register(kwargs, **{name: kwargs.pop(name) for name in _REGISTER_OPTIONS})


def _method(name: str) -> Callable[..., Any]:
    method = attrgetter(name)
    return lambda service, **kw: method(service)(**kw)


@dataclass(frozen=True, slots=True)
class ComputeOperation:
    """Shared descriptor binding a validated request model, service callable, and result codec."""

    name: str
    request_model: type[BaseModel] | None
    service_call: Callable[..., Any]
    result_codec: Callable[[ComputeService, Any], Any] = serialize_compute_result
    job_operation: str = ""
    engine: str = ""

    def validate(self, raw: Any, *, strict: bool | None = None) -> dict[str, Any]:
        """Validate ``raw`` against ``request_model`` and return keyword arguments for ``service_call``."""
        if self.request_model is None:
            return {}
        parsed = (self.request_model.model_validate(raw) if strict is None
                  else self.request_model.model_validate(raw, strict=strict))
        return parsed.model_dump()

    async def invoke(
        self, service: ComputeService, raw: Any = None, *, strict: bool | None = None,
        result_codec: Callable[[ComputeService, Any], Any] | None = None,
    ) -> Any:
        """Validate ``raw``, execute ``service_call`` off the event loop, and encode the response."""
        kwargs = self.validate(raw, strict=strict) if self.request_model is not None else {}
        return await self.invoke_validated(service, kwargs, result_codec=result_codec)

    async def invoke_validated(
        self, service: ComputeService, kwargs: dict[str, Any], *,
        result_codec: Callable[[ComputeService, Any], Any] | None = None,
    ) -> Any:
        """Execute validated input through the background queue when the operation owns a job."""
        if not self.job_operation:
            return (result_codec or self.result_codec)(service, await asyncio.to_thread(self.service_call, service, **kwargs))
        args = dict(kwargs)
        wait = wait_window(args.pop("wait_s"))
        runtime = args.pop("max_runtime_s")
        if runtime is None:
            runtime = args["timeout_s"]
        args["timeout_s"] = runtime
        # Persist a single displayable result including allowlisted artifact URLs for polling clients.
        codec = HTTP_RESULT_CODECS.get(self.name, self.result_codec)
        service.jobs.bind_loop()

        def submit():
            engine = self.engine or service.job_engine(self.job_operation, args)
            return service.jobs.submit(self.job_operation, engine, args, runtime,
                                       lambda: codec(service, self.service_call(service, **args)))

        submitted, completion = await asyncio.to_thread(submit)
        job_id = submitted["job_id"]
        job = await service.jobs.wait(job_id, wait, completion=completion) if wait else submitted
        assert job is not None
        if job["running"]:
            return {"ok": True, **job, "status": "running"}
        result = job["result"] if job["result"] is not None else {"ok": False, "error": job["error"]}
        return {**result, "job_id": job_id, "job_status": job["job_status"], "running": False}


def _mcp_receipt_codec(_service: ComputeService, record: Any) -> dict[str, Any]:
    return {"ok": True, "receipt": record.model_dump(mode="json")} if record is not None else {"ok": False, "error": "Receipt not found"}


COMPUTE_OPERATIONS: dict[str, ComputeOperation] = {
    "status": ComputeOperation("status", None, _method("status")),
    "inspect": ComputeOperation("inspect", InspectRequest, _method("inspect")),
    "quick": ComputeOperation("quick", QuickRequest, _method("quick_compute"), job_operation="quick_compute", engine="python"),
    "eval": ComputeOperation("eval", EvalRequest, _method("evaluate"), job_operation="compute_eval", engine="python"),
    "verify": ComputeOperation("verify", VerifyRequest, _method("verify_claim"), job_operation="compute_verify", engine="python"),
    "matrix": ComputeOperation("matrix", MatrixRequest, _method("analyze_matrix"), job_operation="compute_matrix", engine="python"),
    "sage": ComputeOperation("sage", SageRequest, _method("run_sage"), job_operation="compute_sage", engine="sage"),
    "julia": ComputeOperation("julia", JuliaRequest, _method("run_julia"), job_operation="compute_julia", engine="julia"),
    "octave": ComputeOperation("octave", OctaveRequest, _method("run_octave"), job_operation="compute_octave", engine="octave"),
    "lean_verify": ComputeOperation("lean_verify", LeanVerifyRequest, _method("lean_verify"), job_operation="lean_verify", engine="lean4"),
    "lean_goal": ComputeOperation("lean_goal", LeanGoalRequest, _method("lean.inspect_goal"), job_operation="lean_goal", engine="lean4"),
    "library_search": ComputeOperation("library_search", LibrarySearchRequest, _method("library_search")),
    "library_register": ComputeOperation("library_register", LibraryRegisterRequest, _call_register, job_operation="library_register"),
    "library_call": ComputeOperation("library_call", LibraryCallRequest, _method("library_call"), job_operation="library_call"),
    "library_verify": ComputeOperation("library_verify", LibraryVerifyRequest, _method("library_verify"), job_operation="library_verify"),
    "receipt_get": ComputeOperation("receipt_get", ReceiptGetRequest, _method("record"), _mcp_receipt_codec),
}
HTTP_RESULT_CODECS: dict[str, Callable[[ComputeService, Any], dict[str, Any]]] = {
    "eval": lambda s, r: serialize_compute_result(s, r, include_artifact_urls=True, always_artifact_urls=True),
    "library_call": lambda s, r: serialize_compute_result(s, r, include_artifact_urls=True, always_artifact_urls=False),
    "octave": lambda s, r: serialize_compute_result(s, r, include_artifact_urls=True, always_artifact_urls=False),
}
__all__ = [
    "COMPUTE_OPERATIONS", "ComputeOperation", "ComputeRequestBody", "EvalRequest", "HTTP_RESULT_CODECS",
    "InspectRequest", "JobCancelRequest", "JobWaitRequest", "JuliaRequest", "LeanGoalRequest", "LeanVerifyRequest", "LibraryCallRequest", "LibraryRegisterRequest",
    "LibrarySearchRequest", "LibraryVerifyRequest", "MatrixRequest", "OctaveRequest", "QuickRequest", "ReceiptGetRequest",
    "SageRequest", "VerifyRequest", "serialize_compute_result",
]
