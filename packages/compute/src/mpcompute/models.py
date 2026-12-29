"""Typed data contracts for deterministic math computation, verification, and saved-code artifacts."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

AssumptionDomain = Literal[
    "real",
    "positive",
    "nonnegative",
    "integer",
    "natural",
    "complex",
    "matrix_real",
    "matrix_complex",
    "symmetric",
    "hermitian",
    "invertible",
    "unknown",
]
DiagnosticSeverity = Literal["info", "warning", "error"]
AgreementStatus = Literal[
    "proved",
    "agreed",
    "disagreed",
    "refuted",
    "single_engine",
    "not_checked",
    "failed",
]
ArtifactEngine = Literal["python", "sage", "lean", "julia", "octave"]

_ARTIFACT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,79}$")
_SYMBOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']{0,63}$")


class Assumption(BaseModel):
    """One explicit or inferred mathematical domain assumption."""

    model_config = ConfigDict(extra="forbid")

    name: str
    domain: AssumptionDomain = "unknown"
    shape: tuple[int, int] | None = None
    inferred: bool = False
    note: str = ""

    @field_validator("name")
    @classmethod
    def _valid_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean or not _SYMBOL_NAME_RE.fullmatch(clean):
            raise ValueError(f"Invalid symbol or assumption name: {value!r}")
        return clean

    @field_validator("shape")
    @classmethod
    def _valid_shape(cls, value: tuple[int, int] | None) -> tuple[int, int] | None:
        if value is not None and (value[0] <= 0 or value[1] <= 0):
            raise ValueError(f"Matrix shape dimensions must be positive: {value!r}")
        return value


class DiagnosticNote(BaseModel):
    """Input-health warning, ambiguity flag, or structural diagnostic."""

    model_config = ConfigDict(extra="forbid")

    severity: DiagnosticSeverity
    code: str
    message: str
    suggestion: str = ""


class Counterexample(BaseModel):
    """Concrete refutation witness found across real, complex, boundary, or matrix domains."""

    model_config = ConfigDict(extra="forbid")

    domain: str
    assignment: dict[str, str] = Field(default_factory=dict)
    lhs: str = ""
    rhs: str = ""
    difference: str = ""
    note: str = ""


class EngineRun(BaseModel):
    """Single deterministic execution record from one mathematical engine."""

    model_config = ConfigDict(extra="forbid")

    engine: str
    engine_version: str = ""
    ok: bool
    result: str = ""
    latex: str = ""
    stdout: str = ""
    error: str = ""
    elapsed_ms: int = 0
    details: dict[str, Any] = Field(default_factory=dict)


class ComputeResult(BaseModel):
    """Structured compute or verification output with explicit assumptions and engine receipts."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    kind: str
    normalized: str = ""
    latex: str = ""
    assumptions: list[Assumption] = Field(default_factory=list)
    diagnostics: list[DiagnosticNote] = Field(default_factory=list)
    runs: list[EngineRun] = Field(default_factory=list)
    counterexamples: list[Counterexample] = Field(default_factory=list)
    agreement: AgreementStatus = "single_engine"
    artifacts: list[str] = Field(default_factory=list)
    receipt_id: str = ""
    matrix_summary: dict[str, Any] | None = None
    graph: dict[str, Any] | None = None


class ArtifactCase(BaseModel):
    """One executable regression case attached to a ComputeLibrary artifact."""

    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, Any] = Field(default_factory=dict)
    expected: Any = None
    expected_latex: str = ""
    tol: float = Field(default=1e-9, gt=0, allow_inf_nan=False)
    expect_error: bool = False


class ComputeArtifactSpec(BaseModel):
    """Executable mathematical artifact specification."""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    category: str = "general"
    summary: str = ""
    math_spec: str = ""
    assumptions: list[Assumption] = Field(default_factory=list)
    engine: ArtifactEngine = "python"
    code: str
    entrypoint: str = "run"
    lean_code: str = ""
    cases: list[ArtifactCase] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        clean = value.strip().lower()
        if not _ARTIFACT_ID_RE.fullmatch(clean):
            raise ValueError(f"Invalid artifact id {value!r}; expected lowercase slug matching {_ARTIFACT_ID_RE.pattern}")
        return clean

    @field_validator("title", "code")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Field must be a non-empty string.")
        return value

    @field_validator("entrypoint")
    @classmethod
    def _valid_entrypoint(cls, value: str) -> str:
        clean = value.strip()
        if not _SYMBOL_NAME_RE.fullmatch(clean):
            raise ValueError(f"Invalid entrypoint identifier: {value!r}")
        return clean


class ReceiptRecord(BaseModel):
    """Immutable persisted execution receipt citable by external notes and sessions."""

    model_config = ConfigDict(extra="forbid")

    receipt_id: str
    created_at: float
    kind: str
    input_hash: str
    artifact_id: str = ""
    request: dict[str, Any] = Field(default_factory=dict)
    result: ComputeResult
