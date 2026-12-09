"""Optional explanation jobs, handoff authorization, and Lean verification."""

from .aliases import ModelAliasResolver
from .engine import ExplainerEngine, JobState, TurnState
from .handoff import ConceptHandoffCoordinator, DispatchDecision, HandoffTicket, HandoffWitness
from .lean import LeanCheckResult, LeanChecker
from .runtime import (
    ClaudeExplainRuntime,
    ExplainRuntimeConfig,
    build_explain_cli_argv,
    evaluate_pre_tool_hook,
)

__all__ = [
    "ClaudeExplainRuntime",
    "ConceptHandoffCoordinator",
    "DispatchDecision",
    "ExplainRuntimeConfig",
    "ExplainerEngine",
    "HandoffTicket",
    "HandoffWitness",
    "JobState",
    "LeanCheckResult",
    "LeanChecker",
    "ModelAliasResolver",
    "TurnState",
    "build_explain_cli_argv",
    "evaluate_pre_tool_hook",
]
