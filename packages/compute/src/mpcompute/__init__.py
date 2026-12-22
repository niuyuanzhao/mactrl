"""Deterministic multi-engine mathematical compute core, executable artifact library, and MCP server."""

from __future__ import annotations

from mpcompute.bundle import ComputeBundle, ComputeSettings
from mpcompute.lean import (
    MAX_LSP_HEADER_BYTES,
    STANDARD_AXIOMS,
    LeanChecker,
    LeanCheckResult,
    LeanLspClient,
    LeanSnippetVerifier,
    diagnostics_for,
    discover_lean_paths,
    find_lean_executable,
    goal_failure,
    lean_code_mask,
    split_import_header,
)
from mpcompute.latex import ParsedComputeInput, parse_input
from mpcompute.library import ComputeLibrary, ReceiptStore, default_compute_root
from mpcompute.mcp_server import INSTRUCTIONS, SERVER_NAME, create_compute_mcp_server
from mpcompute.models import (
    AgreementStatus,
    ArtifactCase,
    ArtifactEngine,
    Assumption,
    AssumptionDomain,
    ComputeArtifactSpec,
    ComputeResult,
    Counterexample,
    DiagnosticNote,
    DiagnosticSeverity,
    EngineRun,
    ReceiptRecord,
)
from mpcompute.operations import COMPUTE_OPERATIONS, ComputeOperation
from mpcompute.python_engine import PythonComputeWorker, inspect_expression
from mpcompute.sage_engine import SageComputeWorker, find_fricas_executable, find_sage_executable
from mpcompute.service import ComputeService, quick_payload

__all__ = [
    "AgreementStatus",
    "ArtifactCase",
    "ArtifactEngine",
    "Assumption",
    "AssumptionDomain",
    "COMPUTE_OPERATIONS",
    "ComputeArtifactSpec",
    "ComputeBundle",
    "ComputeLibrary",
    "ComputeOperation",
    "ComputeResult",
    "ComputeService",
    "ComputeSettings",
    "Counterexample",
    "DiagnosticNote",
    "DiagnosticSeverity",
    "EngineRun",
    "INSTRUCTIONS",
    "LeanCheckResult",
    "LeanChecker",
    "LeanLspClient",
    "LeanSnippetVerifier",
    "MAX_LSP_HEADER_BYTES",
    "ParsedComputeInput",
    "PythonComputeWorker",
    "ReceiptRecord",
    "ReceiptStore",
    "SERVER_NAME",
    "STANDARD_AXIOMS",
    "SageComputeWorker",
    "create_compute_mcp_server",
    "default_compute_root",
    "diagnostics_for",
    "discover_lean_paths",
    "find_fricas_executable",
    "find_lean_executable",
    "find_sage_executable",
    "goal_failure",
    "inspect_expression",
    "lean_code_mask",
    "parse_input",
    "quick_payload",
    "split_import_header",
]
