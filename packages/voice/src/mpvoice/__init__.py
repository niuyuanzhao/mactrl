"""Optional voice copilot: live WebSocket sessions, realtime and fallback speech, hooks, and staged actions."""

from .budget import BudgetStatus, RealtimeBudgetTracker, RealtimeQuota, RealtimeUsage
from .drafts import VoiceHub
from .hub import (
    ApprovalIntent,
    ApprovalReject,
    CopilotHub,
    DraftCommitOutcome,
    MessageDeliverer,
    PreparedApproval,
    prepare_approval,
)
from .ws_server import (
    AUDIO_CHUNK_BYTES,
    DEFAULT_APPROVAL_TIMEOUT_S,
    DEFAULT_TIER1_GRACE_S,
    MAX_FALLBACK_PCM_BYTES,
    CopilotSession,
    VoiceBackends,
    VoiceRuntimeController,
    build_voice_socket_handler,
    sanitize_spoken_text,
)

__all__ = [
    "AUDIO_CHUNK_BYTES",
    "ApprovalIntent",
    "ApprovalReject",
    "BudgetStatus",
    "CopilotHub",
    "CopilotSession",
    "DEFAULT_APPROVAL_TIMEOUT_S",
    "DEFAULT_TIER1_GRACE_S",
    "DraftCommitOutcome",
    "MAX_FALLBACK_PCM_BYTES",
    "MessageDeliverer",
    "PreparedApproval",
    "RealtimeBudgetTracker",
    "RealtimeQuota",
    "RealtimeUsage",
    "VoiceBackends",
    "VoiceHub",
    "VoiceRuntimeController",
    "build_voice_socket_handler",
    "prepare_approval",
    "sanitize_spoken_text",
]
